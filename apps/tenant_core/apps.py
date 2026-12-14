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
        from .models_commerce import Order
        from .signals_ops import order_paid_award_coins
        post_save.connect(order_paid_award_coins, sender=Order, dispatch_uid='order_paid_award_coins')
        from .models_memberships import Membership
        from .signals_ops import membership_cancelled_take_back_coins
        post_save.connect(membership_cancelled_take_back_coins, sender=Membership, dispatch_uid='membership_cancelled_take_back_coins')
