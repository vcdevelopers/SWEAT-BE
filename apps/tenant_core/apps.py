from django.apps import AppConfig


class TenantCoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.tenant_core'
    label = 'tenant_core'
    verbose_name = 'Tenant Core (Dedicated DB)'

    def ready(self):
        from django.db.models.signals import post_save
        from .models_users import TenantUser
        from .signals_ops import staff_deactivated_move_leads
        post_save.connect(staff_deactivated_move_leads, sender=TenantUser, dispatch_uid='staff_deactivated_move_leads')
