"""
Tests for the CMS module:
1. Signed /media/ URLs on read & upload + ProtectedMediaView access.
2. HTML entity/tag stripping in ProgramCategoryMedia descriptions.
3. Upload file extension, MIME, and size validation.
4. URL scheme validation on CMS serializers.
5. Strict organization resolution & scoped banner reordering.
6. Orphaned local file cleanup on delete.
"""
import os
import tempfile
import uuid
from types import SimpleNamespace

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.tenant_core.models_cms import CMSBanner, CMSMediaAsset, ProgramCategoryMedia
from apps.tenant_core.models_org import Organization
from apps.tenant_core.models_users import TenantUser
from apps.tenant_core.serializers_cms import (
    CMSBannerSerializer,
    CMSMediaAssetSerializer,
    ProgramCategoryMediaSerializer,
)
from apps.tenant_core.services_cms import (
    MAX_CMS_UPLOAD_BYTES,
    clean_html_description,
    delete_cms_media_files,
    resolve_cms_organization,
    save_cms_uploaded_file,
)
from apps.tenant_core.services_media import is_valid_media_signature, sign_media_url_if_local
from apps.tenant_core.views_cms import CMSBannerViewSet
from apps.tenant_core.views_media import ProtectedMediaView
from config.routers import set_tenant_db_alias

DB = 'tenant_test'


class CMSServiceUnitTests(SimpleTestCase):
    def test_clean_html_description_strips_escaped_markup(self):
        raw = '&lt;p&gt;1:1 Virtual training &amp;amp; coaching.&lt;/p&gt;&lt;span style=&quot;font-size:18px;&quot;&gt;Book now&lt;/span&gt;'
        cleaned = clean_html_description(raw)
        self.assertEqual(cleaned, '1:1 Virtual training & coaching.\nBook now')

    def test_sign_media_url_if_local_signs_only_local_media(self):
        local = sign_media_url_if_local('/media/cms_banners/org1/banner.png')
        self.assertTrue(local.startswith('/media/cms_banners/org1/banner.png?sig='))
        ext = sign_media_url_if_local('https://cdn.example.com/banner.png?w=800')
        self.assertEqual(ext, 'https://cdn.example.com/banner.png?w=800')
        self.assertEqual(sign_media_url_if_local(''), '')

    def test_resolve_cms_organization_raises_without_context(self):
        req = SimpleNamespace(organization=None, user=None)
        with self.assertRaises(PermissionDenied):
            resolve_cms_organization(req, DB)

    def test_banner_serializer_rejects_unsafe_urls(self):
        ser = CMSBannerSerializer(data={
            'title': 'Bad',
            'media_url': 'javascript:alert(1)',
        })
        self.assertFalse(ser.is_valid())
        self.assertIn('media_url', ser.errors)

        ser_link = CMSBannerSerializer(data={
            'title': 'Bad Link',
            'media_url': 'https://cdn.example.com/ok.png',
            'link_type': 'EXTERNAL_URL',
            'link_target': 'javascript:void(0)',
        })
        self.assertFalse(ser_link.is_valid())
        self.assertIn('link_target', ser_link.errors)

    def test_media_asset_serializer_rejects_data_uri(self):
        ser = CMSMediaAssetSerializer(data={
            'title': 'Bad Asset',
            'media_type': 'IMAGE',
            'media_url': 'data:text/html,<script>alert(1)</script>',
        })
        self.assertFalse(ser.is_valid())
        self.assertIn('media_url', ser.errors)


class CMSModuleIntegrationTests(TestCase):
    databases = {'default', 'tenant_test'}

    def setUp(self):
        set_tenant_db_alias(DB)
        self.factory = APIRequestFactory()
        self.org1 = Organization.objects.using(DB).create(
            name='CMS Org 1',
            code=f'CMS1-{uuid.uuid4().hex[:4].upper()}',
            status='ACTIVE',
        )
        self.org2 = Organization.objects.using(DB).create(
            name='CMS Org 2',
            code=f'CMS2-{uuid.uuid4().hex[:4].upper()}',
            status='ACTIVE',
        )
        self.staff = TenantUser.objects.using(DB).create(
            organization=self.org1,
            email=f'cms.{uuid.uuid4().hex[:6]}@test.com',
            phone=f'+9197{uuid.uuid4().int % 10**8:08d}',
            username=f'cms_{uuid.uuid4().hex[:6]}',
            user_type='STAFF',
            status='ACTIVE',
        )

    def tearDown(self):
        set_tenant_db_alias(None)

    def test_upload_validation_and_protected_media_delivery(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(MEDIA_ROOT=tmpdir):
                bad_svg = SimpleUploadedFile('xss.svg', b'<svg></svg>', content_type='image/svg+xml')
                with self.assertRaises(ValueError):
                    save_cms_uploaded_file(bad_svg, 'cms_banners', self.org1, self.staff, DB)

                bad_size = SimpleUploadedFile('big.png', b'x', content_type='image/png')
                bad_size.size = MAX_CMS_UPLOAD_BYTES + 1
                with self.assertRaises(ValueError):
                    save_cms_uploaded_file(bad_size, 'cms_banners', self.org1, self.staff, DB)

                good_png = SimpleUploadedFile('hero.png', b'\x89PNG\r\n\x1a\n', content_type='image/png')
                res = save_cms_uploaded_file(good_png, 'cms_banners', self.org1, self.staff, DB)
                self.assertEqual(res['media_type'], 'IMAGE')
                self.assertIn('?sig=', res['url'])

                rel_path, query = res['url'].split('?', 1)
                rel_path = rel_path.lstrip('/').replace('media/', '', 1)
                sig = query.split('sig=', 1)[1]

                # Unsigned request -> 401
                req_unauth = self.factory.get(f'/media/{rel_path}')
                resp_unauth = ProtectedMediaView.as_view()(req_unauth, path=rel_path)
                self.assertEqual(resp_unauth.status_code, 401)

                # Signed request -> 200
                req_signed = self.factory.get(f'/media/{rel_path}?sig={sig}')
                resp_signed = ProtectedMediaView.as_view()(req_signed, path=rel_path)
                self.assertEqual(resp_signed.status_code, 200)
                resp_signed.close()

    def test_serializers_sign_local_urls_and_clean_category_html(self):
        banner = CMSBanner.objects.using(DB).create(
            organization=self.org1,
            title='Hero',
            media_type='IMAGE',
            media_url='/media/cms_banners/org1/hero.png',
        )
        data = CMSBannerSerializer(banner).data
        self.assertIn('?sig=', data['media_url'])
        sig = data['media_url'].split('sig=', 1)[1]
        from urllib.parse import unquote
        self.assertTrue(is_valid_media_signature(unquote(sig), 'cms_banners/org1/hero.png'))

        cat = ProgramCategoryMedia.objects.using(DB).create(
            organization=self.org1,
            category_name='1 on 1',
            icon_url='/media/cms_categories/org1/icon.png',
            banner_url='https://cdn.example.com/banner.jpg',
            content_description='&lt;p&gt;Hello &lt;b&gt;World&lt;/b&gt;&lt;/p&gt;',
        )
        cat_data = ProgramCategoryMediaSerializer(cat).data
        self.assertIn('?sig=', cat_data['icon_url'])
        self.assertEqual(cat_data['banner_url'], 'https://cdn.example.com/banner.jpg')
        self.assertEqual(cat_data['content_description'], 'Hello World')

    def test_reorder_is_scoped_to_organization(self):
        b1 = CMSBanner.objects.using(DB).create(
            organization=self.org1, title='Org1', media_url='https://cdn.example.com/1.png', display_order=1
        )
        b2 = CMSBanner.objects.using(DB).create(
            organization=self.org2, title='Org2', media_url='https://cdn.example.com/2.png', display_order=1
        )
        req = self.factory.post(
            '/api/v1/admin/cms/banners/reorder/',
            {'items': [{'id': str(b1.id), 'display_order': 5}, {'id': str(b2.id), 'display_order': 9}]},
            format='json',
        )
        from unittest.mock import patch
        force_authenticate(req, user=self.staff)
        req.organization = self.org1
        with patch.object(CMSBannerViewSet, 'permission_classes', []):
            view = CMSBannerViewSet.as_view({'post': 'reorder'})
            resp = view(req)
        self.assertEqual(resp.status_code, 200)
        b1.refresh_from_db(using=DB)
        b2.refresh_from_db(using=DB)
        self.assertEqual(b1.display_order, 5)
        self.assertEqual(b2.display_order, 1)

    def test_delete_cleans_up_orphaned_local_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(MEDIA_ROOT=tmpdir):
                good_png = SimpleUploadedFile('orphan.png', b'\x89PNG\r\n\x1a\n', content_type='image/png')
                res = save_cms_uploaded_file(good_png, 'cms_media', self.org1, self.staff, DB, allow_audio=True)
                clean_url = res['url'].split('?', 1)[0]
                rel_path = clean_url.replace('/media/', '', 1)
                full_path = os.path.join(tmpdir, rel_path)
                self.assertTrue(os.path.isfile(full_path))

                asset = CMSMediaAsset.objects.using(DB).create(
                    organization=self.org1,
                    title='Orphan',
                    media_type='IMAGE',
                    media_url=clean_url,
                )
                asset.delete(using=DB)
                delete_cms_media_files([clean_url], None, DB)
                self.assertFalse(os.path.isfile(full_path))
