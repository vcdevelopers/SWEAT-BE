"""When a staff account stops being active, queue moving its open leads to active reps."""
import logging

from django.db import transaction

logger = logging.getLogger(__name__)


def staff_deactivated_move_leads(sender, instance, created=False, **kwargs):
    try:
        if created:
            return
        inactive = getattr(instance, 'status', 'ACTIVE') != 'ACTIVE' or '.deact' in (getattr(instance, 'email', '') or '')
        if not inactive:
            return
        alias = instance._state.db or 'default'
        from .services_ops_automation import open_recent_leads, tenant_id_from_alias
        if not open_recent_leads(alias).filter(assigned_sales_user_id=instance.id).exists():
            return
        tenant_id = tenant_id_from_alias(alias)
        if not tenant_id:
            return
        owner_id = str(instance.id)

        def _queue():
            try:
                from .tasks import reassign_inactive_owner_leads_task
                reassign_inactive_owner_leads_task.delay(tenant_id, owner_id)
            except Exception as exc:  # hourly sweep will pick it up
                logger.warning("Could not queue lead move for deactivated staff %s: %s", owner_id, exc)

        transaction.on_commit(_queue, using=alias)
    except Exception as exc:
        logger.warning("staff_deactivated_move_leads failed: %s", exc)


def order_paid_award_coins(sender, instance, created=False, **kwargs):
    """When an order becomes fully PAID (any screen or payment route: app, CRM, front desk, POS,
    website, payment link, Razorpay webhook):
      1. deduct the coins the member chose to use at checkout (only now, never before payment), and
      2. award coins on the amount paid.
    Both steps are idempotent per order. Imported (MIGRATION) orders never earn coins.
    When a PAID order is later CANCELLED or REFUNDED, the coins earned on it are taken back."""
    try:
        st = getattr(instance, 'status', None)
        if not getattr(instance, 'user_profile_id', None):
            return
        alias = instance._state.db or 'default'
        order_id = instance.pk
        from .models_rewards import RewardLedger

        if st in ('CANCELLED', 'REFUNDED'):
            if not RewardLedger.objects.using(alias).filter(
                order_id=order_id, transaction_type='EARN', reason_code='PURCHASE_EARN'
            ).exists():
                return
            reason = 'order refunded' if st == 'REFUNDED' else 'order cancelled'

            def _reverse():
                try:
                    from .models_commerce import Order
                    from .services_rewards import ReferralRewardService
                    order = Order.objects.using(alias).filter(pk=order_id).first()
                    if order and order.status in ('CANCELLED', 'REFUNDED'):
                        ReferralRewardService.reverse_order_coins(order, reason, db_alias=alias)
                except Exception as exc:
                    logger.warning("Coins not taken back for order %s: %s", order_id, exc)

            transaction.on_commit(_reverse, using=alias)
            return

        if st != 'PAID':
            return

        def _award():
            try:
                from .models_commerce import Order
                from .services_rewards import ReferralRewardService
                order = Order.objects.using(alias).select_related('user_profile__user').filter(pk=order_id).first()
                if not (order and order.status == 'PAID' and order.user_profile_id):
                    return
                try:
                    ReferralRewardService.settle_order_redemption(order, db_alias=alias)
                except Exception as exc:
                    logger.warning("Coins chosen at checkout not deducted for order %s: %s", order_id, exc)
                if (order.source or '').upper() != 'MIGRATION':
                    ReferralRewardService.process_order_reward_accrual(
                        order=order, user_profile=order.user_profile, db_alias=alias,
                    )
            except Exception as exc:
                logger.warning("Reward coins not awarded for order %s: %s", order_id, exc)

        transaction.on_commit(_award, using=alias)
    except Exception as exc:
        logger.warning("order_paid_award_coins failed: %s", exc)


def membership_cancelled_take_back_coins(sender, instance, created=False, **kwargs):
    """A cancelled membership gives back the coins earned on the order that bought it
    (only when every membership from that order is cancelled)."""
    try:
        if created or getattr(instance, 'status', None) != 'CANCELLED' or not getattr(instance, 'source_order_id', None):
            return
        alias = instance._state.db or 'default'
        order_id = instance.source_order_id

        def _reverse():
            try:
                from .models_commerce import Order
                from .models_memberships import Membership
                from .services_rewards import ReferralRewardService
                if Membership.objects.using(alias).filter(source_order_id=order_id).exclude(status='CANCELLED').exists():
                    return
                order = Order.objects.using(alias).filter(pk=order_id).first()
                if order:
                    ReferralRewardService.reverse_order_coins(order, 'membership cancelled', db_alias=alias)
            except Exception as exc:
                logger.warning("Coins not taken back for cancelled membership order %s: %s", order_id, exc)

        transaction.on_commit(_reverse, using=alias)
    except Exception as exc:
        logger.warning("membership_cancelled_take_back_coins failed: %s", exc)
