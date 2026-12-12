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
        from .models_crm import Lead
        from .services_ops_automation import CLOSED_LEAD_STATUSES, tenant_id_from_alias
        if not Lead.objects.using(alias).filter(assigned_sales_user_id=instance.id).exclude(
                current_status__in=CLOSED_LEAD_STATUSES).exists():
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
