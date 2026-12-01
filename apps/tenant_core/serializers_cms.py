from urllib.parse import urlparse

from rest_framework import serializers

from apps.tenant_core.models_cms import CMSBanner, CMSMediaAsset, ProgramCategoryMedia
from apps.tenant_core.services_cms import clean_html_description
from apps.tenant_core.services_media import sign_media_url_if_local


def validate_cms_url(value: str, *, allow_relative_media: bool = True) -> str:
    """Validate that a CMS URL uses http(s) or a local /media/ path; reject unsafe schemes."""
    if not value:
        return ''
    cleaned = value.strip()
    if not cleaned:
        return ''
    lower = cleaned.lower()
    if lower.startswith(('javascript:', 'data:', 'vbscript:')):
        raise serializers.ValidationError('Unsafe URL scheme is not allowed.')
    if allow_relative_media and cleaned.startswith('/media/'):
        return cleaned.split('?', 1)[0]
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() in ('http', 'https') and parsed.netloc:
        return cleaned
    raise serializers.ValidationError(
        'URL must be an absolute http(s):// URL'
        + (' or a /media/ path.' if allow_relative_media else '.')
    )


class _SignedMediaFieldsMixin:
    """Sign local /media/... URL fields on read so ProtectedMediaView serves <img>/<video> tags."""

    signed_url_fields: tuple[str, ...] = ()
    signed_url_list_fields: tuple[str, ...] = ()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        for field in self.signed_url_fields:
            if data.get(field):
                data[field] = sign_media_url_if_local(data[field])
        for field in self.signed_url_list_fields:
            items = data.get(field)
            if isinstance(items, list):
                data[field] = [
                    sign_media_url_if_local(item) if isinstance(item, str) else item
                    for item in items
                ]
        return data


class CMSBannerSerializer(_SignedMediaFieldsMixin, serializers.ModelSerializer):
    signed_url_fields = ('media_url', 'thumbnail_url')
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    placement_display = serializers.CharField(source='get_placement_display', read_only=True)

    class Meta:
        model = CMSBanner
        fields = [
            'id', 'organization', 'branch', 'branch_name',
            'title', 'subtitle', 'placement', 'placement_display',
            'media_type', 'media_url', 'thumbnail_url', 'media_file',
            'link_type', 'link_target',
            'display_order', 'is_active', 'start_date', 'end_date',
            'created_at', 'updated_at', 'created_by',
        ]
        read_only_fields = ['id', 'organization', 'created_at', 'updated_at', 'created_by']

    def validate_media_url(self, value: str) -> str:
        return validate_cms_url(value)

    def validate_thumbnail_url(self, value: str) -> str:
        return validate_cms_url(value)

    def validate(self, attrs):
        link_type = attrs.get('link_type', getattr(self.instance, 'link_type', 'NONE'))
        link_target = attrs.get('link_target', getattr(self.instance, 'link_target', ''))
        if link_target:
            lower = link_target.strip().lower()
            if lower.startswith(('javascript:', 'data:', 'vbscript:')):
                raise serializers.ValidationError({'link_target': 'Unsafe URL scheme is not allowed.'})
            if link_type == 'EXTERNAL_URL':
                attrs['link_target'] = validate_cms_url(link_target, allow_relative_media=False)
        return attrs


class CMSBannerReorderItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    display_order = serializers.IntegerField(min_value=0)


class ProgramCategoryMediaSerializer(_SignedMediaFieldsMixin, serializers.ModelSerializer):
    signed_url_fields = ('icon_url', 'banner_url', 'video_url')
    signed_url_list_fields = ('showcase_images',)
    program_category_name = serializers.CharField(source='program_category.name', read_only=True)
    class_category_name = serializers.CharField(source='class_category.name', read_only=True)

    class Meta:
        model = ProgramCategoryMedia
        fields = [
            'id', 'organization',
            'program_category', 'program_category_name',
            'class_category', 'class_category_name',
            'category_name', 'category_code', 'tagline',
            'icon_url', 'banner_url', 'content_description',
            'video_url', 'showcase_images',
            'display_order', 'is_active',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'organization', 'created_at', 'updated_at']

    def validate_icon_url(self, value: str) -> str:
        return validate_cms_url(value)

    def validate_banner_url(self, value: str) -> str:
        return validate_cms_url(value)

    def validate_video_url(self, value: str) -> str:
        return validate_cms_url(value)

    def validate_showcase_images(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError('showcase_images must be a list of URLs.')
        return [validate_cms_url(item) for item in value if isinstance(item, str) and item.strip()]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if data.get('content_description'):
            data['content_description'] = clean_html_description(data['content_description'])
        return data


class CMSMediaAssetSerializer(_SignedMediaFieldsMixin, serializers.ModelSerializer):
    signed_url_fields = ('media_url', 'thumbnail_url')
    uploaded_by_name = serializers.SerializerMethodField()

    class Meta:
        model = CMSMediaAsset
        fields = [
            'id', 'organization', 'title', 'description', 'media_type',
            'media_url', 'thumbnail_url', 'media_file',
            'duration_seconds', 'file_size_bytes', 'mime_type', 'tags',
            'is_published', 'created_at', 'updated_at', 'uploaded_by',
            'uploaded_by_name',
        ]
        read_only_fields = ['id', 'organization', 'created_at', 'updated_at', 'uploaded_by']

    def validate_media_url(self, value: str) -> str:
        return validate_cms_url(value)

    def validate_thumbnail_url(self, value: str) -> str:
        return validate_cms_url(value)

    def get_uploaded_by_name(self, obj):
        if obj.uploaded_by:
            return f"{obj.uploaded_by.first_name} {obj.uploaded_by.last_name}".strip() or obj.uploaded_by.email
        return None
