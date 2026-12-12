"""
PulseCube — capture member-facing failures (e.g. blocked class bookings) so admin can see why a
member couldn't act and fix it in one click from the CRM. Capture is best-effort and never raises
into the member flow.
"""
import logging

from django.utils import timezone

logger = logging.getLogger(__name__)


class PulseCubeService:
    # reason_code -> coarse category (for grouping / analytics)
    REASON_CATEGORY_MAP = {
        'MEMBERSHIP_FROZEN': 'FREEZE',
        'MEMBERSHIP_FROZEN_ON_DATE': 'FREEZE',
        'MEMBERSHIP_EXPIRED': 'EXPIRY',
        'MEMBERSHIP_EXPIRED_ON_DATE': 'EXPIRY',
        'MEMBERSHIP_INACTIVE': 'EXPIRY',
        'MEMBERSHIP_NOT_STARTED': 'SCHEDULING',
        'NO_ENTITLEMENT_REMAINING': 'SESSIONS',
        'ZERO_CREDITS_REMAINING': 'SESSIONS',
        'INSUFFICIENT_CREDITS': 'SESSIONS',
        'NO_PASSPORT_INCLUDED': 'PASSPORT',
        'PASSPORT_EXHAUSTED_PURCHASE_ALLOWED': 'PASSPORT',
        'PASSPORT_DISABLED': 'PASSPORT',
        'PARQ_REQUIRED': 'PARQ',
        'PARQ_CONFIG_ERROR': 'PARQ',
        'BRANCH_NOT_PERMITTED': 'BRANCH',
        'CLASS_UNAVAILABLE_AT_BRANCH': 'BRANCH',
        'PROGRAM_UNAVAILABLE_AT_BRANCH': 'BRANCH',
        'PACKAGE_CLASS_EXCLUDED': 'PACKAGE',
        'PACKAGE_CLASS_NOT_INCLUDED': 'PACKAGE',
        'CLASS_FULL': 'CAPACITY',
        'CLASS_AND_WAITLIST_FULL': 'CAPACITY',
        'WAITLIST_FULL': 'CAPACITY',
        'TRIAL_CAPACITY_FULL': 'CAPACITY',
        'CONSECUTIVE_NO_SHOW': 'RESTRICTION',
        'RESTRICTED_NO_SHOW': 'RESTRICTION',
        'FIRST_NO_SHOW': 'RESTRICTION',
        'PAYMENT_APPROVAL_PENDING_LIMIT_REACHED': 'PAYMENT',
    }

    # reason_code -> one-click fix action (a MembershipLifecycleAction the CRM modal opens, or
    # 'PARQ' for the PAR-Q flow; blank = informational, no one-click fix).
    REASON_FIX_MAP = {
        'MEMBERSHIP_FROZEN': 'UNFREEZE',
        'MEMBERSHIP_FROZEN_ON_DATE': 'UNFREEZE',
        'MEMBERSHIP_EXPIRED': 'REACTIVATE',
        'MEMBERSHIP_EXPIRED_ON_DATE': 'REACTIVATE',
        'MEMBERSHIP_INACTIVE': 'REACTIVATE',
        'MEMBERSHIP_NOT_STARTED': 'EDIT_PACKAGE',
        'NO_ENTITLEMENT_REMAINING': 'ADJUST_ENTITLEMENT',
        'ZERO_CREDITS_REMAINING': 'ADJUST_ENTITLEMENT',
        'INSUFFICIENT_CREDITS': 'ADJUST_ENTITLEMENT',
        'NO_PASSPORT_INCLUDED': 'BUY_PASSPORT',
        'PASSPORT_EXHAUSTED_PURCHASE_ALLOWED': 'BUY_PASSPORT',
        'PASSPORT_DISABLED': 'BUY_PASSPORT',
        'PARQ_REQUIRED': 'PARQ',
        'BRANCH_NOT_PERMITTED': 'TRANSFER',
        'CLASS_UNAVAILABLE_AT_BRANCH': 'TRANSFER',
        'PROGRAM_UNAVAILABLE_AT_BRANCH': 'TRANSFER',
        'PACKAGE_CLASS_EXCLUDED': 'UPGRADE',
        'PACKAGE_CLASS_NOT_INCLUDED': 'UPGRADE',
    }

    @classmethod
    def capture(
        cls,
        *,
        organization,
        reason_code,
        message='',
        profile=None,
        user=None,
        membership=None,
        occurrence=None,
        source='MOBILE_APP',
        action='BOOK_CLASS',
        db_alias=None,
    ):
        """Record (or dedupe-increment) a member-facing failure. Best-effort; never raises."""
        try:
            if not organization or not reason_code:
                return None
            alias = db_alias or 'default'
            from .models_govern import PulseCubeEvent

            rc = str(reason_code).upper()
            category = cls.REASON_CATEGORY_MAP.get(rc, 'OTHER')
            fix = cls.REASON_FIX_MAP.get(rc, '')

            u = user or (getattr(profile, 'user', None) if profile else None)
            member_name = ''
            member_number = ''
            member_phone = ''
            if profile is not None:
                member_number = getattr(profile, 'member_number', '') or ''
                fn = getattr(profile, 'first_name_snapshot', '') or ''
                ln = getattr(profile, 'last_name_snapshot', '') or ''
                member_name = (f"{fn} {ln}").strip()
                member_phone = getattr(profile, 'phone', '') or ''
            if u is not None:
                member_name = member_name or (f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}").strip() or (getattr(u, 'full_name', '') or '')
                member_phone = member_phone or (getattr(u, 'phone', '') or '')

            ctx = {}
            if occurrence is not None:
                try:
                    ct = getattr(occurrence, 'class_template', None)
                    br = getattr(occurrence, 'branch', None)
                    ctx = {
                        'occurrence_id': str(occurrence.id),
                        'class_name': getattr(ct, 'name', '') if ct else '',
                        'branch': getattr(br, 'name', '') if br else '',
                        'occurrence_date': (occurrence.occurrence_date.isoformat() if getattr(occurrence, 'occurrence_date', None) else (occurrence.start_at.date().isoformat() if getattr(occurrence, 'start_at', None) else '')),
                    }
                except Exception:
                    ctx = {}

            now = timezone.now()
            existing = None
            if u is not None:
                existing = PulseCubeEvent.objects.using(alias).filter(
                    organization=organization, reason_code=rc, status='OPEN', user=u,
                ).first()

            if existing is not None:
                existing.occurrences_count = (existing.occurrences_count or 1) + 1
                existing.last_seen_at = now
                if message:
                    existing.message = message
                if ctx:
                    existing.context = ctx
                if membership is not None:
                    existing.membership_id = membership.id
                existing.suggested_fix = fix or existing.suggested_fix
                existing.save(using=alias, update_fields=[
                    'occurrences_count', 'last_seen_at', 'message', 'context',
                    'membership_id', 'suggested_fix', 'updated_at',
                ])
                return existing

            return PulseCubeEvent.objects.using(alias).create(
                organization=organization,
                user=u,
                user_profile_id=(profile.id if profile is not None else None),
                membership_id=(membership.id if membership is not None else None),
                member_name=member_name,
                member_number=member_number,
                member_phone=member_phone,
                reason_code=rc,
                category=category,
                action=action,
                source=source,
                message=message or '',
                suggested_fix=fix,
                context=ctx,
                status='OPEN',
                first_seen_at=now,
                last_seen_at=now,
            )
        except Exception as exc:
            logger.warning("PulseCube capture failed (reason=%s): %s", reason_code, exc)
            return None

    @classmethod
    def record_system_event(cls, *, organization, reason_code, category, status, title, message='',
                            suggested_fix='', context=None, source='SYSTEM', action='SYSTEM',
                            db_alias=None, add_count=1):
        """Record a non-member operational event (Meta form, staff leads...). One row per
        context['dedupe_key']: repeats increment occurrences. An IGNORED row stays ignored (counted
        silently); a RESOLVED row is reopened only for a new OPEN problem. Best-effort; never raises."""
        try:
            from .models_govern import PulseCubeEvent
            alias = db_alias or 'default'
            ctx = dict(context or {})
            ctx['title'] = title
            key = ctx.get('dedupe_key')
            now = timezone.now()
            existing = None
            if key:
                existing = (PulseCubeEvent.objects.using(alias)
                            .filter(organization=organization, reason_code=reason_code, context__dedupe_key=key)
                            .order_by('-last_seen_at').first())
            if existing is not None and (existing.status in ('OPEN', 'AUTO_FIXED', 'IGNORED') or status != 'OPEN'):
                existing.occurrences_count = (existing.occurrences_count or 0) + max(1, int(add_count or 1))
                existing.last_seen_at = now
                existing.message = message or existing.message
                prev = existing.context if isinstance(existing.context, dict) else {}
                if 'moved' in ctx and 'moved' in prev and existing.status == 'AUTO_FIXED':
                    ctx['total_moved'] = int(prev.get('total_moved', prev.get('moved', 0)) or 0) + int(ctx.get('moved') or 0)
                existing.context = ctx
                if existing.status == 'RESOLVED' and status == 'AUTO_FIXED':
                    existing.status = 'AUTO_FIXED'
                existing.save(using=alias, update_fields=['occurrences_count', 'last_seen_at', 'message', 'context', 'status', 'updated_at'])
                return existing
            return PulseCubeEvent.objects.using(alias).create(
                organization=organization, member_name='', reason_code=reason_code, category=category,
                action=action, source=source, message=message or '', suggested_fix=suggested_fix or '',
                context=ctx, status=status, occurrences_count=max(1, int(add_count or 1)),
                first_seen_at=now, last_seen_at=now,
                resolved_at=(now if status == 'AUTO_FIXED' else None),
            )
        except Exception as exc:
            logger.warning("PulseCube system event failed (reason=%s): %s", reason_code, exc)
            return None

    @classmethod
    def resolve(cls, event, user=None, note='', status='RESOLVED', db_alias=None):
        alias = db_alias or 'default'
        event.status = status
        event.resolved_by_user = user
        event.resolved_at = timezone.now()
        if note:
            event.resolution_note = note
        event.save(using=alias, update_fields=[
            'status', 'resolved_by_user', 'resolved_at', 'resolution_note', 'updated_at',
        ])
        return event
