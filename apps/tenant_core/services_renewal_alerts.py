"""
services_renewal_alerts.py — Lean v1 Alert Generator for Renewals, Follow-ups, and Missed Calls.
Generates deduplicated InAppNotification records for:
1. Memberships expiring in 7, 3, or 0 days (T-7, T-3, T-0).
2. Renewal follow-ups due or overdue (UserProfile.renewal_followup_at).
3. CRM Lead follow-ups due or overdue (SalesFollowupTask).

Ownership rule:
  assigned_user -> BRANCH_MANAGER (for the member/lead's branch) -> ORG_ADMIN.
"""

import logging
from datetime import timedelta

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)


def resolve_alert_recipients(alias: str, org, assigned_user=None, branch=None) -> list:
    """Return [assigned_user], else branch managers for branch, else ORG_ADMINs."""
    if assigned_user is not None and getattr(assigned_user, 'status', 'ACTIVE') == 'ACTIVE':
        return [assigned_user]

    from .models_users import TenantUser, UserBranch

    def _by_role(role_code):
        return (
            TenantUser.objects.using(alias)
            .filter(status='ACTIVE',
                    role_assignments__role__code=role_code,
                    role_assignments__status='ACTIVE')
        )

    if branch is not None:
        branch_user_ids = list(
            UserBranch.objects.using(alias)
            .filter(branch=branch)
            .values_list('user_id', flat=True)
        )
        managers = list(
            _by_role('BRANCH_MANAGER')
            .filter(Q(id__in=branch_user_ids) | Q(home_branch=branch))
            .distinct()
        )
        if managers:
            return managers

    org_qs = _by_role('ORG_ADMIN').distinct()
    if org is not None:
        org_qs = org_qs.filter(organization=org)
    return list(org_qs[:10])


def create_dedup_notification(
    alias: str,
    org,
    user,
    notification_type: str,
    title: str,
    message: str,
    deep_link: str,
    idempotency_key: str,
    data: dict | None = None,
) -> bool:
    """Create an InAppNotification if (user, idempotency_key) does not already exist."""
    from .models_govern import InAppNotification

    if not user or not org:
        return False

    if InAppNotification.objects.using(alias).filter(user=user, idempotency_key=idempotency_key).exists():
        return False

    InAppNotification.objects.using(alias).create(
        organization=org,
        user=user,
        notification_type=notification_type,
        title=title[:200],
        message=message,
        deep_link=deep_link[:255],
        idempotency_key=idempotency_key[:255],
        data=data or {},
    )
    return True


def generate_renewal_and_followup_alerts(alias: str, org) -> None:
    """
    Throttled (once per 60s per tenant DB) check that emits InAppNotification rows
    for expiring memberships (T-7, T-3, T-0), due renewal follow-ups, and overdue lead follow-ups.
    """
    if not org:
        return

    cache_key = f"renewal_followup_alerts_lock:{alias}"
    if cache.get(cache_key):
        return
    cache.set(cache_key, True, timeout=25)

    try:
        from .models_crm import SalesFollowupTask
        from .models_memberships import Membership
        from .models_workforce import UserProfile

        now = timezone.now()
        today = now.date()

        # 1. Memberships expiring in 7, 3, or 0 days
        target_dates = [today, today + timedelta(days=3), today + timedelta(days=7)]
        expiring = (
            Membership.objects.using(alias)
            .filter(status='ACTIVE', end_date__in=target_dates)
            .select_related(
                'user_profile',
                'user_profile__user',
                'user_profile__renewal_assigned_to',
                'package',
                'home_branch',
            )[:100]
        )
        for m in expiring:
            days_left = (m.end_date - today).days
            profile = m.user_profile
            if not profile:
                continue
            member_name = (
                f"{profile.first_name_snapshot or getattr(profile.user, 'first_name', '')} "
                f"{profile.last_name_snapshot or getattr(profile.user, 'last_name', '')}"
            ).strip() or getattr(profile.user, 'email', 'Member')
            pkg_name = m.package.name if m.package else 'Membership'

            if days_left == 0:
                title = f"Expires Today: {member_name}"
                msg = f"{member_name}'s {pkg_name} expires today ({m.end_date.isoformat()})."
            else:
                title = f"Expiring in {days_left}d: {member_name}"
                msg = f"{member_name}'s {pkg_name} expires in {days_left} days ({m.end_date.isoformat()})."

            recipients = resolve_alert_recipients(
                alias, org, assigned_user=profile.renewal_assigned_to, branch=m.home_branch or profile.preferred_branch
            )
            for recipient in recipients:
                create_dedup_notification(
                    alias=alias,
                    org=org,
                    user=recipient,
                    notification_type='RENEWAL_EXPIRY',
                    title=title,
                    message=msg,
                    deep_link=f"/members/client-360?memberId={profile.id}",
                    idempotency_key=f"membership_expiry:{m.id}:{days_left}",
                    data={'member_id': str(profile.id), 'membership_id': str(m.id), 'days_left': days_left},
                )

        # 2. Renewal follow-ups due or overdue
        due_renewals = (
            UserProfile.objects.using(alias)
            .filter(renewal_followup_at__isnull=False, renewal_followup_at__lte=now)
            .select_related('user', 'renewal_assigned_to', 'preferred_branch')[:50]
        )
        for p in due_renewals:
            member_name = (
                f"{p.first_name_snapshot or getattr(p.user, 'first_name', '')} "
                f"{p.last_name_snapshot or getattr(p.user, 'last_name', '')}"
            ).strip() or getattr(p.user, 'email', 'Member')
            dt_key = p.renewal_followup_at.strftime('%Y%m%d%H%M')
            recipients = resolve_alert_recipients(
                alias, org, assigned_user=p.renewal_assigned_to, branch=p.preferred_branch
            )
            for recipient in recipients:
                create_dedup_notification(
                    alias=alias,
                    org=org,
                    user=recipient,
                    notification_type='RENEWAL_FOLLOWUP_DUE',
                    title=f"Renewal Call Due: {member_name}",
                    message=f"Scheduled renewal follow-up for {member_name} is due.",
                    deep_link=f"/members/client-360?memberId={p.id}",
                    idempotency_key=f"renewal_followup:{p.id}:{dt_key}",
                    data={'member_id': str(p.id)},
                )

        # 3. Lead follow-ups due or overdue (assigned person only, or branch manager fallback)
        due_tasks = (
            SalesFollowupTask.objects.using(alias)
            .filter(status='PENDING', due_at__lte=now)
            .select_related('lead', 'assigned_to_user', 'lead__branch')[:50]
        )
        for task in due_tasks:
            lead = task.lead
            lead_name = getattr(lead, 'full_name', '') or getattr(lead, 'name', '') or 'Lead'
            dt_key = task.due_at.strftime('%Y%m%d%H%M')
            recipients = resolve_alert_recipients(
                alias,
                org,
                assigned_user=task.assigned_to_user,
                branch=getattr(lead, 'branch', None) if lead else None,
            )
            for recipient in recipients:
                create_dedup_notification(
                    alias=alias,
                    org=org,
                    user=recipient,
                    notification_type='FOLLOWUP_OVERDUE',
                    title=f"Follow-up Overdue: {lead_name}",
                    message=f"Scheduled follow-up for {lead_name} is past due.",
                    deep_link="/crm/follow-ups",
                    idempotency_key=f"lead_followup:{task.id}:{dt_key}",
                    data={'task_id': str(task.id), 'lead_id': str(lead.id) if lead else None},
                )
    except Exception as exc:
        logger.warning("generate_renewal_and_followup_alerts failed: %s", exc)
