from django.db.models import Q
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.tenant_core.context import get_current_tenant_db_alias
from apps.tenant_core.models_cms import CMSBanner, CMSMediaAsset, ProgramCategoryMedia
from apps.tenant_core.permissions import RequireActiveTenantAndOrg, TenantRBACPermission
from apps.tenant_core.serializers_cms import (
    CMSBannerReorderItemSerializer,
    CMSBannerSerializer,
    CMSMediaAssetSerializer,
    ProgramCategoryMediaSerializer,
)
from apps.tenant_core.services_cms import (
    delete_cms_media_files,
    resolve_cms_organization,
    save_cms_uploaded_file,
    sync_program_category_media,
)


def _handle_cms_upload(request, folder: str, allow_audio: bool = False) -> Response:
    uploaded = request.FILES.get('file') or request.FILES.get('media_file')
    if not uploaded:
        return Response(
            {'error': 'No file provided. Expected field "file".'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    alias = get_current_tenant_db_alias() or 'default'
    org = resolve_cms_organization(request, alias)
    try:
        payload = save_cms_uploaded_file(
            uploaded=uploaded,
            folder=folder,
            org=org,
            user=getattr(request, 'user', None),
            alias=alias,
            allow_audio=allow_audio,
        )
    except ValueError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(payload, status=status.HTTP_201_CREATED)


class CMSBannerViewSet(viewsets.ModelViewSet):
    """
    Admin CRUD for home screen & promo banners.
    """
    serializer_class = CMSBannerSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'cms'
    required_submodule = 'banners'
    required_permission = 'cms.banners.view'
    permission_action_map = {
        'create': 'cms.banners.manage',
        'update': 'cms.banners.manage',
        'partial_update': 'cms.banners.manage',
        'destroy': 'cms.banners.manage',
        'reorder': 'cms.banners.manage',
        'upload_media': 'cms.banners.manage',
    }

    def get_queryset(self):
        alias = get_current_tenant_db_alias() or 'default'
        org = resolve_cms_organization(self.request, alias)
        qs = CMSBanner.objects.using(alias).select_related('branch', 'organization').filter(
            organization=org
        )
        placement = self.request.query_params.get('placement')
        if placement:
            qs = qs.filter(placement=placement)
        is_active = self.request.query_params.get('is_active')
        if is_active is not None:
            qs = qs.filter(is_active=is_active.lower() in ('true', '1'))
        return qs

    def perform_create(self, serializer):
        alias = get_current_tenant_db_alias() or 'default'
        org = resolve_cms_organization(self.request, alias)
        user = getattr(self.request, 'user', None)
        tenant_user = getattr(user, 'tenant_user', None) if user else None
        serializer.save(organization=org, created_by=tenant_user)

    def perform_destroy(self, instance):
        alias = get_current_tenant_db_alias() or 'default'
        urls = [instance.media_url, instance.thumbnail_url]
        file_obj = instance.media_file
        instance.delete(using=alias)
        delete_cms_media_files(urls, file_obj, alias)

    @action(detail=False, methods=['post'], url_path='reorder')
    def reorder(self, request):
        """
        Bulk update display orders: payload = [{"id": "<uuid>", "display_order": 0}, ...]
        """
        alias = get_current_tenant_db_alias() or 'default'
        org = resolve_cms_organization(request, alias)
        raw_items = request.data if isinstance(request.data, list) else request.data.get('items', [])
        serializer = CMSBannerReorderItemSerializer(data=raw_items, many=True)
        serializer.is_valid(raise_exception=True)
        for item in serializer.validated_data:
            CMSBanner.objects.using(alias).filter(
                id=item['id'], organization=org
            ).update(display_order=item['display_order'])
        return Response({'status': 'reordered', 'count': len(serializer.validated_data)})

    @action(detail=False, methods=['post'], url_path='upload-media')
    def upload_media(self, request):
        """
        Accepts a direct file upload (video or image) for CMS banners.
        """
        return _handle_cms_upload(request, folder='cms_banners', allow_audio=False)


class ProgramCategoryMediaViewSet(viewsets.ModelViewSet):
    """
    Admin management for Program Category Visual Assets (Pilates, Bootcamp).
    """
    serializer_class = ProgramCategoryMediaSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'cms'
    required_submodule = 'categories'
    required_permission = 'cms.categories.view'
    permission_action_map = {
        'create': 'cms.categories.manage',
        'update': 'cms.categories.manage',
        'partial_update': 'cms.categories.manage',
        'destroy': 'cms.categories.manage',
        'sync_categories': 'cms.categories.manage',
        'upload_media': 'cms.categories.manage',
    }

    def get_queryset(self):
        alias = get_current_tenant_db_alias() or 'default'
        org = resolve_cms_organization(self.request, alias)
        return ProgramCategoryMedia.objects.using(alias).select_related(
            'program_category', 'class_category', 'organization'
        ).filter(organization=org)

    def perform_create(self, serializer):
        alias = get_current_tenant_db_alias() or 'default'
        org = resolve_cms_organization(self.request, alias)
        serializer.save(organization=org)

    @action(detail=False, methods=['post'], url_path='sync-categories')
    def sync_categories(self, request):
        """
        Auto-populates ProgramCategoryMedia entries for any existing ClassCategory or ProgramCategory
        that do not yet have CMS records.
        """
        alias = get_current_tenant_db_alias() or 'default'
        org = resolve_cms_organization(request, alias)
        return Response(sync_program_category_media(org, alias))

    @action(detail=False, methods=['post'], url_path='upload-media')
    def upload_media(self, request):
        """
        Accepts a direct file upload (image or video) for Program Category assets.
        """
        return _handle_cms_upload(request, folder='cms_categories', allow_audio=False)


class CMSMediaAssetViewSet(viewsets.ModelViewSet):
    """
    Admin Media Library for Images, Audio, and Video files.
    """
    serializer_class = CMSMediaAssetSerializer
    permission_classes = [RequireActiveTenantAndOrg, TenantRBACPermission]
    required_module = 'cms'
    required_submodule = 'media'
    required_permission = 'cms.media.view'
    permission_action_map = {
        'create': 'cms.media.upload',
        'update': 'cms.media.upload',
        'partial_update': 'cms.media.upload',
        'upload_media': 'cms.media.upload',
        'destroy': 'cms.media.delete',
    }

    def get_queryset(self):
        alias = get_current_tenant_db_alias() or 'default'
        org = resolve_cms_organization(self.request, alias)
        qs = CMSMediaAsset.objects.using(alias).select_related('uploaded_by', 'organization').filter(
            organization=org
        )
        media_type = self.request.query_params.get('media_type')
        if media_type:
            qs = qs.filter(media_type=media_type.upper())
        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(Q(title__icontains=search) | Q(description__icontains=search))
        return qs

    def perform_create(self, serializer):
        alias = get_current_tenant_db_alias() or 'default'
        org = resolve_cms_organization(self.request, alias)
        user = getattr(self.request, 'user', None)
        tenant_user = getattr(user, 'tenant_user', None) if user else None
        serializer.save(organization=org, uploaded_by=tenant_user)

    def perform_destroy(self, instance):
        alias = get_current_tenant_db_alias() or 'default'
        urls = [instance.media_url, instance.thumbnail_url]
        file_obj = instance.media_file
        instance.delete(using=alias)
        delete_cms_media_files(urls, file_obj, alias)

    @action(detail=False, methods=['post'], url_path='upload-media')
    def upload_media(self, request):
        """
        Accepts a direct file upload (image, video, or audio) for Media Library assets.
        """
        return _handle_cms_upload(request, folder='cms_media', allow_audio=True)


class MobileCMSHomeFeedView(APIView):
    """
    High-performance API for Mobile App Home Screen to consume:
    - Active Hero Banners & Promo Banners
    - Program Categories with Icons, Banners & Descriptions (Pilates, Bootcamp)
    - Featured Media Assets (Videos & Audio)
    """
    # Public consumer home-screen feed (read-only); tenant resolved via _resolve_mobile_tenant_and_db.
    permission_classes = [AllowAny]

    def get(self, request):
        from apps.tenant_core.views_mobile import _resolve_mobile_tenant_and_db
        alias, _tenant = _resolve_mobile_tenant_and_db(request)
        if not alias:
            alias = get_current_tenant_db_alias() or 'default'
        now = timezone.now()
        branch_id = request.query_params.get('branch_id')

        banners_qs = CMSBanner.objects.using(alias).filter(
            is_active=True
        ).filter(
            Q(start_date__isnull=True) | Q(start_date__lte=now)
        ).filter(
            Q(end_date__isnull=True) | Q(end_date__gte=now)
        )
        if branch_id:
            banners_qs = banners_qs.filter(Q(branch_id=branch_id) | Q(branch__isnull=True))
        else:
            banners_qs = banners_qs.filter(branch__isnull=True)

        hero_banners = CMSBannerSerializer(banners_qs.filter(placement='HOME_HERO'), many=True).data
        promo_cards = CMSBannerSerializer(banners_qs.filter(placement='HOME_PROMO'), many=True).data
        offers_slider = CMSBannerSerializer(banners_qs.filter(placement='OFFERS_SLIDER'), many=True).data

        categories_qs = ProgramCategoryMedia.objects.using(alias).filter(is_active=True).order_by('display_order')
        categories_data = ProgramCategoryMediaSerializer(categories_qs, many=True).data

        featured_media_qs = CMSMediaAsset.objects.using(alias).filter(is_published=True).order_by('-created_at')[:10]
        media_data = CMSMediaAssetSerializer(featured_media_qs, many=True).data

        return Response({
            'banners': {
                'hero': hero_banners,
                'promo': promo_cards,
                'offers': offers_slider,
            },
            'program_categories': categories_data,
            'featured_media': media_data,
            'timestamp': now.isoformat(),
        })
