import hashlib
import html
import logging
import mimetypes
import os
import re
import uuid
from pathlib import Path
from typing import Optional

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Q
from rest_framework.exceptions import PermissionDenied

from apps.tenant_core.context import get_current_tenant_db_alias
from apps.tenant_core.models_rbac import (
    ModuleCatalog, SubmoduleCatalog, Permission, Role,
    RolePermissionSet, RolePermissionSetItem, RoleModuleAccess, RoleSubmoduleAccess
)
from apps.tenant_core.services_media import resolve_media_file, sign_media_url_if_local

logger = logging.getLogger(__name__)

MAX_CMS_UPLOAD_BYTES = 150 * 1024 * 1024  # 150 MB

IMAGE_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp', '.gif'}
VIDEO_EXTENSIONS = {'.mp4', '.mov', '.webm', '.m4v'}
AUDIO_EXTENSIONS = {'.mp3', '.wav', '.ogg', '.m4a', '.aac'}

FORBIDDEN_MIME_TYPES = {
    'text/html',
    'application/xhtml+xml',
    'image/svg+xml',
    'application/javascript',
    'text/javascript',
    'application/x-sh',
    'application/x-executable',
    'application/x-msdownload',
}

_TAG_BREAK_RE = re.compile(r'<\s*(br|/p|/div|/li|/h[1-6])\b[^>]*>', re.IGNORECASE)
_HTML_TAG_RE = re.compile(r'<[^>]+>')
_WHITESPACE_RE = re.compile(r'[ \t\r\f\v]+')
_MULTI_NEWLINE_RE = re.compile(r'\n{3,}')


def resolve_cms_organization(request, alias: str):
    """Resolve the active Organization from the authenticated request; never fall back to first active."""
    from apps.tenant_core.models_org import Organization

    org = getattr(request, 'organization', None)
    if org is not None:
        return org
    user = getattr(request, 'user', None)
    tenant_user = getattr(user, 'tenant_user', None) if user else None
    if tenant_user is not None and getattr(tenant_user, 'organization', None) is not None:
        return tenant_user.organization
    org_id = getattr(user, 'organization_id', None) if user else None
    if org_id:
        org = Organization.objects.using(alias).filter(id=org_id).first()
        if org is not None:
            return org
    raise PermissionDenied('Organization context could not be resolved.')


def clean_html_description(raw: Optional[str]) -> str:
    """Unescape HTML entities and strip markup tags into clean readable text."""
    if not raw:
        return ''
    text = str(raw)
    for _ in range(2):
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    text = _TAG_BREAK_RE.sub('\n', text)
    text = _HTML_TAG_RE.sub('', text)
    lines = [_WHITESPACE_RE.sub(' ', line).strip() for line in text.splitlines()]
    cleaned = '\n'.join(line for line in lines if line)
    return _MULTI_NEWLINE_RE.sub('\n\n', cleaned).strip()


def save_cms_uploaded_file(
    uploaded,
    folder: str,
    org,
    user,
    alias: str,
    allow_audio: bool = False,
) -> dict:
    """Validate and save an uploaded CMS image, video, or audio file to MEDIA_ROOT."""
    from apps.tenant_core.models_infra import File

    orig_name = getattr(uploaded, 'name', '') or 'media_file'
    ext = os.path.splitext(orig_name)[1].lower()
    allowed_exts = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS | (AUDIO_EXTENSIONS if allow_audio else set())
    if ext not in allowed_exts:
        allowed_str = ', '.join(sorted(allowed_exts))
        raise ValueError(f'Unsupported file extension "{ext}". Allowed: {allowed_str}.')

    declared_size = getattr(uploaded, 'size', None)
    if declared_size is not None and declared_size > MAX_CMS_UPLOAD_BYTES:
        raise ValueError('File exceeds maximum allowed size of 150 MB.')

    content_type = (
        (getattr(uploaded, 'content_type', '') or mimetypes.guess_type(orig_name)[0] or '')
        .split(';', 1)[0]
        .strip()
        .lower()
    )
    if content_type in FORBIDDEN_MIME_TYPES:
        raise ValueError(f'Disallowed MIME type "{content_type}".')

    if ext in VIDEO_EXTENSIONS:
        media_type = 'VIDEO'
        default_mime = 'video/mp4'
    elif ext in AUDIO_EXTENSIONS:
        media_type = 'AUDIO'
        default_mime = 'audio/mpeg'
    else:
        media_type = 'IMAGE'
        default_mime = 'image/jpeg'

    if content_type and not (
        content_type.startswith(f'{media_type.lower()}/')
        or content_type == 'application/octet-stream'
    ):
        raise ValueError(f'MIME type "{content_type}" does not match {media_type.lower()} file "{ext}".')

    org_id = str(org.id)
    safe_name = re.sub(r'[^a-zA-Z0-9._-]', '_', os.path.basename(orig_name))
    filename = f'{uuid.uuid4().hex[:8]}_{safe_name}'

    media_root = getattr(settings, 'MEDIA_ROOT', None) or (Path(settings.BASE_DIR) / 'media')
    target_dir = Path(media_root) / folder / org_id
    target_dir.mkdir(parents=True, exist_ok=True)
    file_path = target_dir / filename

    total_bytes = 0
    sha256 = hashlib.sha256()
    try:
        with open(file_path, 'wb') as out_f:
            if hasattr(uploaded, 'chunks'):
                for chunk in uploaded.chunks():
                    total_bytes += len(chunk)
                    if total_bytes > MAX_CMS_UPLOAD_BYTES:
                        raise ValueError('File exceeds maximum allowed size of 150 MB.')
                    sha256.update(chunk)
                    out_f.write(chunk)
            else:
                data = uploaded.read()
                total_bytes = len(data)
                if total_bytes > MAX_CMS_UPLOAD_BYTES:
                    raise ValueError('File exceeds maximum allowed size of 150 MB.')
                sha256.update(data)
                out_f.write(data)
    except Exception:
        if file_path.exists():
            try:
                file_path.unlink()
            except OSError:
                logger.warning('Failed to clean up partial CMS upload at %s', file_path)
        raise

    media_url = f'/media/{folder}/{org_id}/{filename}'
    tenant_user = getattr(user, 'tenant_user', None) if user else None
    file_rec = None
    try:
        file_rec = File.objects.using(alias).create(
            owner_type='ORGANIZATION',
            owner_id=org.id,
            file_name=orig_name,
            original_file_name=orig_name,
            file_size=total_bytes,
            mime_type=content_type or default_mime,
            checksum=sha256.hexdigest(),
            storage_provider='LOCAL',
            object_key=f'{folder}/{org_id}/{filename}',
            uploaded_by=tenant_user,
        )
    except (DatabaseError, ValueError) as exc:
        logger.exception('Failed to record CMS File metadata for %s: %s', media_url, exc)

    return {
        'url': sign_media_url_if_local(media_url),
        'file_name': orig_name,
        'file_size': total_bytes,
        'media_type': media_type,
        'mime_type': content_type or default_mime,
        'file_id': str(file_rec.id) if file_rec else None,
    }


def _extract_cms_rel_path(url: Optional[str]) -> Optional[str]:
    if not url or not isinstance(url, str):
        return None
    clean = url.split('?', 1)[0]
    if clean.startswith('/media/cms_'):
        return clean[len('/media/'):].lstrip('/')
    return None


def delete_cms_media_files(urls: list[Optional[str]], file_obj, alias: str) -> None:
    """Remove local CMS files from disk if no remaining CMS records reference them."""
    from apps.tenant_core.models_cms import CMSBanner, CMSMediaAsset, ProgramCategoryMedia

    for url in urls:
        rel_path = _extract_cms_rel_path(url)
        if not rel_path:
            continue
        base_url = f'/media/{rel_path}'
        still_used = (
            CMSBanner.objects.using(alias).filter(
                Q(media_url__startswith=base_url) | Q(thumbnail_url__startswith=base_url)
            ).exists()
            or CMSMediaAsset.objects.using(alias).filter(
                Q(media_url__startswith=base_url) | Q(thumbnail_url__startswith=base_url)
            ).exists()
            or ProgramCategoryMedia.objects.using(alias).filter(
                Q(icon_url__startswith=base_url)
                | Q(banner_url__startswith=base_url)
                | Q(video_url__startswith=base_url)
            ).exists()
        )
        if still_used:
            continue
        full_path = resolve_media_file(rel_path)
        if full_path and os.path.isfile(full_path):
            try:
                os.remove(full_path)
            except OSError as exc:
                logger.warning('Failed to delete orphaned CMS media file %s: %s', full_path, exc)

    if file_obj is not None:
        try:
            file_obj.delete(using=alias)
        except DatabaseError as exc:
            logger.warning('Failed to delete CMS File record %s: %s', getattr(file_obj, 'id', None), exc)


def sync_program_category_media(org, alias: str) -> dict:
    """Populate ProgramCategoryMedia entries for ClassCategory and ProgramCategory records."""
    from apps.tenant_core.models_catalog import ProgramCategory
    from apps.tenant_core.models_classes import ClassCategory
    from apps.tenant_core.models_cms import ProgramCategoryMedia

    created_count = 0
    for cc in ClassCategory.objects.using(alias).all():
        existing = ProgramCategoryMedia.objects.using(alias).filter(
            organization=org
        ).filter(Q(class_category=cc) | Q(category_name__iexact=cc.name)).first()
        if not existing:
            ProgramCategoryMedia.objects.using(alias).create(
                organization=org,
                class_category=cc,
                category_name=cc.name,
                category_code=cc.name.upper().replace(' ', '_'),
                tagline=f'Experience the transformative power of {cc.name}',
                content_description=clean_html_description(cc.description)
                or f'Comprehensive training program for {cc.name}.',
                is_active=True,
            )
            created_count += 1

    for pc in ProgramCategory.objects.using(alias).all():
        existing = ProgramCategoryMedia.objects.using(alias).filter(
            organization=org
        ).filter(Q(program_category=pc) | Q(category_name__iexact=pc.name)).first()
        if not existing:
            ProgramCategoryMedia.objects.using(alias).create(
                organization=org,
                program_category=pc,
                category_name=pc.name,
                category_code=pc.code or pc.name.upper().replace(' ', '_'),
                tagline=f'Empowering health with {pc.name}',
                content_description=clean_html_description(pc.description)
                or f'Official curriculum for {pc.name}.',
                is_active=True,
            )
            created_count += 1

    return {
        'status': 'synced',
        'created_count': created_count,
        'total_categories': ProgramCategoryMedia.objects.using(alias).filter(organization=org).count(),
    }


def seed_cms_rbac(db_alias=None):
    """
    Ensure the CMS module, its submodules, and all CMS permissions are registered in the
    tenant database catalog, and grant full access to administrator roles.
    """
    alias = db_alias or get_current_tenant_db_alias() or 'default'
    
    with transaction.atomic(using=alias):
        # 1. Module Catalog
        mod, _ = ModuleCatalog.objects.using(alias).get_or_create(
            module_code='cms',
            defaults={
                'code': 'cms',
                'name': 'Content Management System',
                'source_module_id': uuid.uuid4(),
                'is_enabled': True,
                'status': 'ACTIVE',
            }
        )
        if not mod.is_enabled:
            mod.is_enabled = True
            mod.save(using=alias)

        # 2. Submodule Catalog
        submodules_def = [
            ('banners', 'Home & Section Banners', 'Manage home hero sliders, promo banners, and deep links'),
            ('categories', 'Category Media & Content', 'Manage visual icons, banners, and descriptions for Pilates & Bootcamp'),
            ('media', 'Media Library', 'Upload and manage images, audio tracks, and video clips for the app'),
        ]
        submods = {}
        for sm_code, sm_name, sm_desc in submodules_def:
            sm, _ = SubmoduleCatalog.objects.using(alias).get_or_create(
                module=mod,
                submodule_code=sm_code,
                defaults={
                    'code': sm_code,
                    'name': sm_name,
                    'description': sm_desc,
                    'source_submodule_id': uuid.uuid4(),
                    'is_enabled': True,
                    'status': 'ACTIVE',
                }
            )
            submods[sm_code] = sm

        # 3. Permissions
        perms_def = [
            ('cms.banners.view', 'banners', 'view', 'View CMS Banners'),
            ('cms.banners.manage', 'banners', 'manage', 'Manage CMS Banners'),
            ('cms.categories.view', 'categories', 'view', 'View Category Media'),
            ('cms.categories.manage', 'categories', 'manage', 'Manage Category Media'),
            ('cms.media.view', 'media', 'view', 'View Media Library'),
            ('cms.media.upload', 'media', 'upload', 'Upload Media Assets'),
            ('cms.media.delete', 'media', 'delete', 'Delete Media Assets'),
        ]
        created_perms = []
        for p_code, sm_code, act, lbl in perms_def:
            p_obj, _ = Permission.objects.using(alias).get_or_create(
                permission_code=p_code,
                defaults={
                    'module': mod,
                    'submodule': submods.get(sm_code),
                    'code': p_code,
                    'label': lbl,
                    'action': act,
                }
            )
            created_perms.append(p_obj)

        # 4. Activate for Administrator Roles
        admin_roles = Role.objects.using(alias).filter(code__in=['ORG_ADMIN', 'ADMIN', 'SUPER_ADMIN'])
        for role in admin_roles:
            perm_set = RolePermissionSet.objects.using(alias).filter(role=role, is_active=True).first()
            if not perm_set:
                perm_set = RolePermissionSet.objects.using(alias).create(
                    organization=role.organization,
                    role=role,
                    name=f"{role.name} Permission Set",
                    is_active=True
                )

            for p in created_perms:
                RolePermissionSetItem.objects.using(alias).get_or_create(
                    permission_set=perm_set,
                    permission=p,
                    defaults={'is_allowed': True, 'granted': True}
                )

            RoleModuleAccess.objects.using(alias).update_or_create(
                role=role,
                module=mod,
                defaults={
                    'permission_set': perm_set,
                    'can_access': True,
                    'is_visible': True,
                }
            )

            for sm in submods.values():
                RoleSubmoduleAccess.objects.using(alias).update_or_create(
                    role=role,
                    submodule=sm,
                    defaults={
                        'permission_set': perm_set,
                        'can_access': True,
                        'is_visible': True,
                    }
                )

    return True
