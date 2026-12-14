"""
apps/tenant_core/tasks.py — Asynchronous Celery Tasks for Tenant DSR & Privacy Operations.

Provides:
- process_dsr_export_task: Compiles personal data, generates export package, saves file metadata, completes request.
- process_dsr_erasure_task: Irreversibly pseudonymizes/anonymizes user PII, deactivates user, preserves immutable audit log.
"""

import uuid
import json
import logging
from celery import shared_task
from django.utils import timezone
from django.db.models import Q
from django.core.serializers.json import DjangoJSONEncoder

from .models_privacy import PrivacyRequest, ConsentRecord, TenantAuditEvent
from .models_users import TenantUser
from .models_infra import File
from .audit import emit_audit_event
from apps.tenant_core.context import tenant_database_context
from config.routers import TenantRoutingError

logger = logging.getLogger(__name__)


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.process_dsr_export_task',
    max_retries=2,
    default_retry_delay=10,
    acks_late=True,
)
def process_dsr_export_task(self, tenant_id: str = None, privacy_request_id: str = None, **kwargs) -> dict:
    """
    Executes DSR Right of Access / Data Portability export workflow asynchronously.
    Requires trusted tenant_id and privacy_request_id.
    Strictly establishes tenant_database_context and fails closed if missing or invalid.
    """
    if not tenant_id or not privacy_request_id:
        logger.error("DSR export task failed closed: tenant_id and privacy_request_id are mandatory.")
        return {'status': 'FAILED', 'error': 'tenant_id and privacy_request_id are required'}

    if kwargs.get('db_alias') == 'default':
        logger.error("DSR export task rejected: Tenant operations must never execute against Master DB ('default').")
        return {'status': 'FAILED', 'error': "Tenant tasks cannot execute on 'default' database."}

    from .context import tenant_database_context
    from config.routers import TenantRoutingError

    try:
        with tenant_database_context(tenant_id) as db_alias:
            logger.info("Starting DSR export task for tenant '%s', request '%s' on alias '%s'", tenant_id, privacy_request_id, db_alias)

            try:
                req = PrivacyRequest.objects.using(db_alias).select_related('user').get(id=privacy_request_id)
            except PrivacyRequest.DoesNotExist:
                logger.error("PrivacyRequest '%s' not found on DB alias '%s' for tenant '%s'", privacy_request_id, db_alias, tenant_id)
                return {'status': 'FAILED', 'error': 'PrivacyRequest not found'}

            req.status = 'IN_PROGRESS'
            req.save(using=db_alias, update_fields=['status', 'updated_at'])

            user = req.user

            # 1. Compile all personal data categories from tenant database
            user_data = {
                'id': str(user.id),
                'email': user.email,
                'first_name': user.first_name,
                'last_name': user.last_name,
                'phone': user.phone,
                'status': user.status,
                'is_login_allowed': user.is_login_allowed,
                'created_at': user.created_at.isoformat() if user.created_at else None,
                'home_branch_id': str(user.home_branch_id) if user.home_branch_id else None,
            }

            consents = list(
                ConsentRecord.objects.using(db_alias).filter(user=user).values(
                    'id', 'purpose__code', 'purpose__name', 'status', 'notice_version',
                    'granted_at', 'withdrawn_at', 'capture_source', 'created_at'
                )
            )

            audit_logs = list(
                TenantAuditEvent.objects.using(db_alias).filter(actor=user).values(
                    'id', 'action', 'resource_type', 'resource_id', 'created_at'
                )[:200]
            )

            export_payload = {
                'export_metadata': {
                    'privacy_request_id': str(req.id),
                    'request_type': req.request_type,
                    'generated_at': timezone.now().isoformat(),
                    'user_id': str(user.id),
                },
                'user_profile': user_data,
                'consent_records': consents,
                'audit_activity_summary': audit_logs,
            }

            payload_json = json.dumps(export_payload, cls=DjangoJSONEncoder, indent=2)
            payload_bytes = payload_json.encode('utf-8')

            # 2. Store export file record in File table
            file_id = uuid.uuid4()
            object_key = f"tenants/privacy_exports/{user.id}/{req.id}.json"

            file_obj = File.objects.using(db_alias).create(
                id=file_id,
                owner_type='TenantUser',
                owner_id=user.id,
                file_name=f"privacy_export_{user.id}_{req.id}.json",
                original_file_name=f"privacy_export_{user.id}.json",
                storage_provider='ZATA_S3',
                bucket_reference='zata-private-storage',
                object_key=object_key,
                mime_type='application/json',
                file_size=len(payload_bytes),
                checksum=str(hash(payload_bytes)),
                classification='CONFIDENTIAL',
                uploaded_by=user,
            )

            # 3. Update PrivacyRequest to COMPLETED with resolution and evidence
            now = timezone.now()
            req.status = 'COMPLETED'
            req.completed_at = now
            req.resolution = 'Personal data export package generated successfully.'
            req.evidence = {
                'file_id': str(file_obj.id),
                'object_key': object_key,
                'file_size_bytes': len(payload_bytes),
                'consents_count': len(consents),
                'audit_events_count': len(audit_logs),
            }
            req.save(using=db_alias, update_fields=['status', 'completed_at', 'resolution', 'evidence', 'updated_at'])

            # 4. Emit auditable event
            try:
                emit_audit_event(
                    action='DSR_EXPORT_COMPLETED',
                    resource_type='PrivacyRequest',
                    resource_id=req.id,
                    actor_type='SYSTEM_JOB',
                    after_state={'status': 'COMPLETED', 'file_id': str(file_obj.id)},
                    description=f"DSR {req.request_type} export completed asynchronously for user {user.email}.",
                    db_alias=db_alias,
                )
            except Exception as e:
                logger.warning("Failed to emit audit event for DSR export: %s", e)

            logger.info("Successfully completed DSR export for request '%s'", req.id)
            return {
                'status': 'COMPLETED',
                'privacy_request_id': str(req.id),
                'file_id': str(file_obj.id),
            }
    except TenantRoutingError as tre:
        logger.error("DSR export task failed to resolve tenant database context for tenant '%s': %s", tenant_id, tre)
        return {'status': 'FAILED', 'error': str(tre)}


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.process_dsr_erasure_task',
    max_retries=2,
    default_retry_delay=10,
    acks_late=True,
)
def process_dsr_erasure_task(self, tenant_id: str = None, privacy_request_id: str = None, **kwargs) -> dict:
    """
    Executes DSR Right to Erasure / Deletion workflow asynchronously.
    Requires trusted tenant_id and privacy_request_id.
    Strictly establishes tenant_database_context and fails closed if missing or invalid.
    """
    if not tenant_id or not privacy_request_id:
        logger.error("DSR erasure task failed closed: tenant_id and privacy_request_id are mandatory.")
        return {'status': 'FAILED', 'error': 'tenant_id and privacy_request_id are required'}

    if kwargs.get('db_alias') == 'default':
        logger.error("DSR erasure task rejected: Tenant operations must never execute against Master DB ('default').")
        return {'status': 'FAILED', 'error': "Tenant tasks cannot execute on 'default' database."}

    from .context import tenant_database_context
    from config.routers import TenantRoutingError

    try:
        with tenant_database_context(tenant_id) as db_alias:
            logger.info("Starting DSR erasure task for tenant '%s', request '%s' on alias '%s'", tenant_id, privacy_request_id, db_alias)

            try:
                req = PrivacyRequest.objects.using(db_alias).select_related('user').get(id=privacy_request_id)
            except PrivacyRequest.DoesNotExist:
                logger.error("PrivacyRequest '%s' not found on DB alias '%s' for tenant '%s'", privacy_request_id, db_alias, tenant_id)
                return {'status': 'FAILED', 'error': 'PrivacyRequest not found'}

            req.status = 'IN_PROGRESS'
            req.save(using=db_alias, update_fields=['status', 'updated_at'])

            user = req.user
            original_email = user.email

            # 1. Pseudonymize / Anonymize user PII
            pseudonym = uuid.uuid4().hex[:8]
            user.email = f"anonymized_{pseudonym}@privacy.deleted"
            user.first_name = "Anonymized"
            user.last_name = "User"
            user.phone = ""
            user.avatar_url = ""
            user.is_login_allowed = False
            user.status = 'INACTIVE'
            user.save(using=db_alias, update_fields=[
                'email', 'first_name', 'last_name', 'phone', 'avatar_url',
                'is_login_allowed', 'status', 'updated_at'
            ])

            # 2. Update ConsentRecords for this user
            ConsentRecord.objects.using(db_alias).filter(user=user, status='GRANTED').update(
                status='WITHDRAWN',
                withdrawn_at=timezone.now(),
                notes='Automatically withdrawn upon DSR erasure request execution.'
            )

            # 3. Complete PrivacyRequest
            now = timezone.now()
            req.status = 'COMPLETED'
            req.completed_at = now
            req.resolution = 'Personal data irreversibly anonymized, consents revoked, and user deactivated in compliance with erasure request.'
            req.evidence = {
                'original_email_redacted': f"{original_email[:2]}***@{original_email.split('@')[-1]}" if '@' in original_email else '***',
                'anonymized_pseudonym': pseudonym,
                'completed_at': now.isoformat(),
            }
            req.save(using=db_alias, update_fields=['status', 'completed_at', 'resolution', 'evidence', 'updated_at'])

            # 4. Emit audit event
            try:
                emit_audit_event(
                    action='DSR_ERASURE_COMPLETED',
                    resource_type='PrivacyRequest',
                    resource_id=req.id,
                    actor_type='SYSTEM_JOB',
                    after_state={'status': 'COMPLETED', 'user_id': str(user.id)},
                    description=f"DSR Erasure anonymized user {pseudonym}.",
                    db_alias=db_alias,
                )
            except Exception as e:
                logger.warning("Failed to emit audit event for DSR erasure: %s", e)

            logger.info("Successfully completed DSR erasure for request '%s'", req.id)
            return {
                'status': 'COMPLETED',
                'privacy_request_id': str(req.id),
                'user_id': str(user.id),
            }
    except TenantRoutingError as tre:
        logger.error("DSR erasure task failed to resolve tenant database context for tenant '%s': %s", tenant_id, tre)
        return {'status': 'FAILED', 'error': str(tre)}


def _resolve_outbox_timestamp(event, *keys: str):
    """
    Distinguishes an absent timestamp from an invalid or naive timestamp in outbox event payloads.
    Returns:
        (should_proceed: bool, override_dt: Optional[datetime])
        - If none of the keys exist in event.payload (legacy event):
          returns (True, None) -> Caller falls back to current model timestamp.
        - If a key exists and contains a valid timezone-aware ISO string:
          returns (True, aware_dt) -> Caller uses override_dt.
        - If a key exists and is malformed, invalid, or naive (missing tz offset):
          returns (False, None) -> Caller suppresses dispatch and logs warning.
    """
    payload = getattr(event, 'payload', None) or {}
    matched_key = None
    for k in keys:
        if k in payload:
            matched_key = k
            break

    # 1. Genuinely legacy event: no timestamp key was provided in payload
    if matched_key is None:
        return (True, None)

    raw_val = payload[matched_key]
    if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
        logger.warning(
            "Outbox event %s (%s) aggregate %s contains empty timestamp for key '%s'. Suppressing dispatch.",
            event.id, event.event_type, event.aggregate_id, matched_key
        )
        return (False, None)

    dt = None
    from datetime import datetime
    if isinstance(raw_val, datetime):
        dt = raw_val
    elif isinstance(raw_val, str):
        try:
            from django.utils.dateparse import parse_datetime
            dt = parse_datetime(raw_val)
        except Exception as exc:
            logger.warning(
                "Outbox event %s (%s) aggregate %s contains unparseable timestamp '%s' for key '%s': %s. Suppressing dispatch.",
                event.id, event.event_type, event.aggregate_id, raw_val, matched_key, exc
            )
            return (False, None)
    else:
        logger.warning(
            "Outbox event %s (%s) aggregate %s contains non-string timestamp '%s' (type %s) for key '%s'. Suppressing dispatch.",
            event.id, event.event_type, event.aggregate_id, raw_val, type(raw_val).__name__, matched_key
        )
        return (False, None)

    if dt is None:
        logger.warning(
            "Outbox event %s (%s) aggregate %s parse_datetime returned None for '%s'. Suppressing dispatch.",
            event.id, event.event_type, event.aggregate_id, raw_val
        )
        return (False, None)

    # 2. Check for naive datetime (missing timezone offset)
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        logger.warning(
            "Outbox event %s (%s) aggregate %s contains naive timestamp without timezone '%s'. Suppressing dispatch.",
            event.id, event.event_type, event.aggregate_id, raw_val
        )
        return (False, None)

    return (True, dt)


@shared_task(bind=True, acks_late=True, max_retries=3)
def process_domain_outbox_events_task(self, tenant_id: str, limit: int = 50, **kwargs):
    """
    Scans and dispatches pending DomainOutboxEvents within the specified tenant DB.
    Guarantees retry-safe, decoupled asynchronous event delivery.
    """
    if not tenant_id:
        return {'status': 'FAILED', 'error': 'tenant_id is required'}

    try:
        with tenant_database_context(tenant_id) as db_alias:
            from .models_audit_outbox import DomainOutboxEvent

            now = timezone.now()
            events = DomainOutboxEvent.objects.using(db_alias).filter(
                Q(status='PENDING') |
                Q(status='FAILED', next_attempt_at__lte=now)
            ).order_by('created_at')[:limit]

            published = 0
            failed = 0

            for event in events:
                event.status = 'PROCESSING'
                event.save(using=db_alias, update_fields=['status', 'updated_at'])

                try:
                    if event.event_type == 'CRM_TRIAL_BOOKED':
                        from apps.tenant_core.communication.whatsapp_automation import WhatsAppAutomationService
                        from apps.tenant_core.models_crm import TrialBooking
                        trial_id = event.aggregate_id or event.payload.get('trial_id')
                        if trial_id:
                            tb = TrialBooking.objects.using(db_alias).select_related('lead', 'branch', 'branch__organization').filter(id=trial_id).first()
                            if tb:
                                can_dispatch, override_dt = _resolve_outbox_timestamp(event, 'scheduled_start')
                                if can_dispatch:
                                    WhatsAppAutomationService.send_sarvam_trial_booking_confirmation(
                                        tb, db_alias=db_alias, scheduled_start_override=override_dt, force=True
                                    )
                                else:
                                    logger.warning("Suppressed CRM_TRIAL_BOOKED dispatch for event %s due to malformed timestamp.", event.id)
                    elif event.event_type == 'CRM_TRIAL_RESCHEDULED':
                        from apps.tenant_core.communication.whatsapp_automation import WhatsAppAutomationService
                        from apps.tenant_core.models_crm import TrialBooking
                        trial_id = event.aggregate_id or event.payload.get('trial_id')
                        if trial_id:
                            tb = TrialBooking.objects.using(db_alias).select_related('lead', 'branch', 'branch__organization').filter(id=trial_id).first()
                            if tb:
                                can_dispatch, override_dt = _resolve_outbox_timestamp(event, 'new_start', 'scheduled_start')
                                if can_dispatch:
                                    WhatsAppAutomationService.send_sarvam_trial_reschedule_confirmation(
                                        tb, db_alias=db_alias, scheduled_start_override=override_dt, force=True
                                    )
                                else:
                                    logger.warning("Suppressed CRM_TRIAL_RESCHEDULED dispatch for event %s due to malformed timestamp.", event.id)
                    elif event.event_type == 'CRM_TRIAL_CANCELLED':
                        from apps.tenant_core.communication.whatsapp_automation import WhatsAppAutomationService
                        from apps.tenant_core.models_crm import TrialBooking
                        trial_id = event.aggregate_id or event.payload.get('trial_id')
                        if trial_id:
                            tb = TrialBooking.objects.using(db_alias).select_related('lead', 'branch', 'branch__organization').filter(id=trial_id).first()
                            if tb:
                                can_dispatch, override_dt = _resolve_outbox_timestamp(event, 'cancelled_start', 'scheduled_start')
                                if can_dispatch:
                                    WhatsAppAutomationService.send_sarvam_trial_cancellation(
                                        tb, db_alias=db_alias, scheduled_start_override=override_dt, force=True
                                    )
                                else:
                                    logger.warning("Suppressed CRM_TRIAL_CANCELLED dispatch for event %s due to malformed timestamp.", event.id)

                    # 2. Generic Automation Engine consumption
                    try:
                        from apps.tenant_core.automation.engine import AutomationEngine
                        AutomationEngine.handle_domain_event(event, db_alias=db_alias)
                    except Exception as auto_err:
                        logger.error("AutomationEngine error processing event %s: %s", event.id, auto_err, exc_info=True)

                    logger.info(
                        "Dispatched domain outbox event %s (%s) for aggregate %s:%s",
                        event.id, event.event_type, event.aggregate_type, event.aggregate_id
                    )
                    event.status = 'PUBLISHED'
                    event.published_at = timezone.now()
                    event.save(using=db_alias, update_fields=['status', 'published_at', 'updated_at'])
                    published += 1
                except Exception as exc:
                    logger.error("Failed to dispatch outbox event %s: %s", event.id, exc)
                    event.attempt_count += 1
                    event.last_error = str(exc)
                    if event.attempt_count >= 5:
                        event.status = 'FAILED'
                    else:
                        backoff = 2 ** event.attempt_count * 10
                        event.next_attempt_at = timezone.now() + timedelta(seconds=backoff)
                        event.status = 'FAILED'
                    event.save(using=db_alias, update_fields=['attempt_count', 'last_error', 'next_attempt_at', 'status', 'updated_at'])
                    failed += 1

            return {
                'status': 'COMPLETED',
                'tenant_id': str(tenant_id),
                'published': published,
                'failed': failed,
            }
    except TenantRoutingError as tre:
        logger.error("Outbox task failed to resolve tenant context for tenant '%s': %s", tenant_id, tre)
        return {'status': 'FAILED', 'error': str(tre)}


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.process_trial_reminders_periodic_task',
    max_retries=1,
    acks_late=True,
)
def process_trial_reminders_periodic_task(self, tenant_id: str = None, **kwargs) -> dict:
    """
    Periodic task to scan and execute due trial reminders for a tenant.
    Dispatches notifications based on active CRMTrialReminderPolicy and TrialBooking.
    """
    if not tenant_id:
        return {'status': 'FAILED', 'error': 'tenant_id is mandatory'}

    from .context import tenant_database_context
    from .communication.service import CommunicationService

    with tenant_database_context(tenant_id) as db_alias:
        dispatched = CommunicationService.process_due_trial_reminders()
        return {
            'status': 'COMPLETED',
            'tenant_id': str(tenant_id),
            'dispatched_count': len(dispatched),
        }


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.process_due_waiting_automations_periodic_task',
    max_retries=1,
    acks_late=True,
)
def process_due_waiting_automations_periodic_task(self, tenant_id: str = None, **kwargs) -> dict:
    """
    Periodic task to scan and resume due WAITING automation step executions.
    Safe across worker crashes and multiple workers using SELECT FOR UPDATE SKIP LOCKED.
    """
    if not tenant_id:
        return {'status': 'FAILED', 'error': 'tenant_id is mandatory'}

    from .context import tenant_database_context
    from apps.tenant_core.automation.engine import AutomationEngine

    with tenant_database_context(tenant_id) as db_alias:
        resumed = AutomationEngine.resume_due_waiting_executions(db_alias=db_alias)
        return {
            'status': 'COMPLETED',
            'tenant_id': str(tenant_id),
            'resumed_count': resumed,
        }


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.generate_rolling_occurrences_task',
    max_retries=2,
    acks_late=True,
)
def generate_rolling_occurrences_task(self, tenant_id: str = None, days_ahead: int = 30, **kwargs) -> dict:
    """
    Automated rolling occurrence generation task:
    Iterates through all ACTIVE ClassScheduleRule records for the tenant,
    generating occurrences from today to (today + days_ahead).
    Idempotent: uses get_or_create/existence checks on unique slots.
    """
    if not tenant_id:
        return {'status': 'FAILED', 'error': 'tenant_id is mandatory'}

    from datetime import timedelta
    from django.utils import timezone
    from .context import tenant_database_context
    from .models_classes import ClassScheduleRule
    from .services_classes import ClassSchedulingService

    today = timezone.now().date()
    end_date = today + timedelta(days=days_ahead)

    with tenant_database_context(tenant_id) as db_alias:
        rules = ClassScheduleRule.objects.using(db_alias).filter(status='ACTIVE')
        total_created = 0
        rules_count = rules.count()
        for rule in rules:
            created = ClassSchedulingService.generate_occurrences_from_rule(
                rule=rule,
                from_date=today,
                to_date=end_date,
                db_alias=db_alias,
            )
            total_created += len(created)

        logger.info(
            "generate_rolling_occurrences_task: tenant=%s rules=%d created=%d horizon=%dd",
            tenant_id, rules_count, total_created, days_ahead
        )
        return {
            'status': 'COMPLETED',
            'tenant_id': str(tenant_id),
            'rules_processed': rules_count,
            'occurrences_created': total_created,
            'days_ahead': days_ahead,
        }


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.process_booking_auto_cancellations_periodic_task',
    max_retries=2,
    acks_late=True,
)
def process_booking_auto_cancellations_periodic_task(self, tenant_id: str = None, dry_run: bool = False, **kwargs) -> dict:
    """
    Periodic task to scan, evaluate, and auto-cancel expired unpaid and unconfirmed bookings
    within an isolated tenant database context.
    Protected against duplicate executions with distributed locks and database-level row locks.
    """
    if not tenant_id:
        return {'status': 'FAILED', 'error': 'tenant_id is mandatory'}

    from .context import tenant_database_context
    from .services_booking_policy import BookingPolicyService

    try:
        with tenant_database_context(tenant_id) as db_alias:
            results = BookingPolicyService.process_auto_cancellations(
                tenant_id=tenant_id,
                dry_run=dry_run,
                db_alias=db_alias,
            )
            return {
                'status': 'COMPLETED',
                'tenant_id': str(tenant_id),
                'results': results,
            }
    except Exception as exc:
        logger.error("Auto-cancellation periodic task failed for tenant %s: %s", tenant_id, exc, exc_info=True)
        return {'status': 'FAILED', 'tenant_id': str(tenant_id), 'error': str(exc)}




@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.recycle_stale_leads_periodic_task',
    max_retries=2,
    acks_late=True,
)
def recycle_stale_leads_periodic_task(self, tenant_id: str = None, dry_run: bool = False, **kwargs) -> dict:
    """
    Periodic task to scan and auto-recycle stale leads (uncontacted > 4h SLA breach, dormant > 7d)
    across active tenant organizations.
    """
    from .context import tenant_database_context
    from .models_org import Organization
    from .services_lead_recycling import LeadRecyclingService

    if tenant_id:
        tenant_ids = [tenant_id]
    else:
        try:
            from apps.master.models import TenantDataSource
            tenant_ids = list(
                TenantDataSource.objects.using('default').filter(
                    status='ACTIVE'
                ).values_list('tenant_id', flat=True)
            )
        except Exception:
            tenant_ids = []

    total_results = []
    for tid in tenant_ids:
        try:
            with tenant_database_context(tid) as db_alias:
                orgs = Organization.objects.using(db_alias).filter(status='ACTIVE')
                for org in orgs:
                    res = LeadRecyclingService.run_tenant_recycling(
                        organization=org,
                        sla_hours=4,
                        dormant_days=7,
                        db_alias=db_alias,
                        dry_run=dry_run,
                    )
                    total_results.append(res)
        except Exception as exc:
            logger.error('recycle_stale_leads_periodic_task error for tenant %s: %s', tid, exc)

    return {
        'status': 'COMPLETED',
        'tenants_processed': len(tenant_ids),
        'results': total_results,
    }


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.expire_overdue_memberships_periodic_task',
    max_retries=2,
    acks_late=True,
)
def expire_overdue_memberships_periodic_task(self, tenant_id: str = None, max_scan: int = 500, **kwargs) -> dict:
    """
    Periodic task to transition overdue ACTIVE memberships (end_date < today) to EXPIRED,
    expire active entitlements with ledger entries, and update member profile statuses.
    """
    from .services_memberships import MembershipLifecycleService

    if tenant_id:
        tenant_ids = [tenant_id]
    else:
        try:
            from apps.master.models import TenantDataSource
            tenant_ids = list(
                TenantDataSource.objects.using('default')
                .filter(status='ACTIVE')
                .values_list('tenant_id', flat=True)
            )
        except Exception:
            tenant_ids = []

    total_results = []
    for tid in tenant_ids:
        try:
            with tenant_database_context(tid) as db_alias:
                res = MembershipLifecycleService.expire_overdue_memberships(
                    db_alias=db_alias,
                    max_scan=max_scan,
                )
                if res.get('expired_memberships') or res.get('errors'):
                    logger.info("Expired overdue memberships tenant=%s: %s", tid, res)
                total_results.append({'tenant_id': str(tid), 'results': res})
        except Exception as exc:
            logger.error("expire_overdue_memberships_periodic_task error for tenant %s: %s", tid, exc, exc_info=True)

    return {
        'status': 'COMPLETED',
        'tenants_processed': len(tenant_ids),
        'results': total_results,
    }


# Ensure specialized task modules are loaded and registered when Celery imports tasks.py
from .tasks_voice_calling import (  # noqa: F401
    trigger_automated_sarvam_call_task,
    process_trial_voice_reminders_task,
)
from .tasks_meta_leads import (  # noqa: F401
    process_meta_lead_import_task,
    recover_meta_imports_periodic_task,
)
from .tasks_body_scan import (  # noqa: F401
    run_assessment_body_scan,
)
from .tasks_transformation import (  # noqa: F401
    run_assessment_transformation,
)


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.process_trial_whatsapp_lifecycle_periodic_task',
    max_retries=2,
    acks_late=True,
)
def process_trial_whatsapp_lifecycle_periodic_task(self, tenant_id: str = None, **kwargs) -> dict:
    """
    Authoritative periodic task for the 7-stage WhatsApp trial messaging engine:
    1. Attendance confirmation requests with 1-tap Confirm / Reschedule buttons (T-90 min).
    2. Pre-class reminders with turnstile QR code entry pass (T-20 to T-30 min, Confirmed only).
    3. Class started +4 min notifications for late arrivals.
    4. Post-trial feedback & branch-specific Google review requests (Attended only).
    5. Late rebook window reminders (+24h after unconfirmed auto-cancellation).
    """
    from .context import tenant_database_context
    from apps.tenant_core.communication.whatsapp_automation import WhatsAppAutomationService

    if tenant_id:
        tenant_ids = [tenant_id]
    else:
        try:
            from apps.master.models import TenantDataSource
            tenant_ids = list(
                TenantDataSource.objects.using('default').filter(
                    status='ACTIVE'
                ).values_list('tenant_id', flat=True)
            )
        except Exception:
            tenant_ids = []

    total_results = []
    for tid in tenant_ids:
        try:
            with tenant_database_context(tid) as db_alias:
                res = WhatsAppAutomationService.process_trial_whatsapp_lifecycle(db_alias=db_alias)
                total_results.append({'tenant_id': str(tid), 'results': res})
        except Exception as exc:
            logger.error("process_trial_whatsapp_lifecycle_periodic_task error for tenant %s: %s", tid, exc, exc_info=True)

    return {
        'status': 'COMPLETED',
        'tenants_processed': len(tenant_ids),
        'results': total_results,
    }


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.expire_overdue_memberships_periodic_task',
    max_retries=2,
    acks_late=True,
)
def expire_overdue_memberships_periodic_task(self, tenant_id: str = None, max_scan: int = 500, **kwargs) -> dict:
    """
    Periodic task to transition overdue ACTIVE memberships (end_date < today) to EXPIRED,
    expire active entitlements with ledger entries, and update member profile statuses.
    """
    from .services_memberships import MembershipLifecycleService

    if tenant_id:
        tenant_ids = [tenant_id]
    else:
        try:
            from apps.master.models import TenantDataSource
            tenant_ids = list(
                TenantDataSource.objects.using('default')
                .filter(status='ACTIVE')
                .values_list('tenant_id', flat=True)
            )
        except Exception:
            tenant_ids = []

    total_results = []
    for tid in tenant_ids:
        try:
            with tenant_database_context(tid) as db_alias:
                res = MembershipLifecycleService.expire_overdue_memberships(
                    db_alias=db_alias,
                    max_scan=max_scan,
                )
                if res.get('expired_memberships') or res.get('errors'):
                    logger.info("Expired overdue memberships tenant=%s: %s", tid, res)
                total_results.append({'tenant_id': str(tid), 'results': res})
        except Exception as exc:
            logger.error("expire_overdue_memberships_periodic_task error for tenant %s: %s", tid, exc, exc_info=True)

    return {
        'status': 'COMPLETED',
        'tenants_processed': len(tenant_ids),
        'results': total_results,
    }


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.reconcile_pending_payment_orders_periodic_task',
    max_retries=2,
    acks_late=True,
)
def reconcile_pending_payment_orders_periodic_task(self, tenant_id: str = None, dry_run: bool = False, **kwargs) -> dict:
    """
    Periodic safety-net: scan PENDING_PAYMENT orders and converge them against the Razorpay API.
    - captured/authorized gateway payment -> finalize (idempotent: activate / extend / stamp PAID),
    - no gateway payment and past the expiry window -> mark CANCELLED.
    Covers the 'paid but never verified' gap (e.g. app closed after payment) when no webhook is wired.
    """
    from .context import tenant_database_context
    from .services_razorpay import RazorpayReconciliationService
    import os as _os

    grace_minutes = int(_os.getenv('RZP_RECONCILE_GRACE_MINUTES', '15'))
    expire_hours = int(_os.getenv('RZP_RECONCILE_EXPIRE_HOURS', '72'))
    max_scan = int(_os.getenv('RZP_RECONCILE_MAX_SCAN', '200'))

    if tenant_id:
        tenant_ids = [tenant_id]
    else:
        try:
            from apps.master.models import TenantDataSource
            tenant_ids = list(
                TenantDataSource.objects.using('default').filter(
                    status='ACTIVE'
                ).values_list('tenant_id', flat=True)
            )
        except Exception:
            tenant_ids = []

    total_results = []
    for tid in tenant_ids:
        try:
            with tenant_database_context(tid) as db_alias:
                res = RazorpayReconciliationService.reconcile_pending_orders(
                    db_alias=db_alias,
                    grace_minutes=grace_minutes,
                    expire_hours=expire_hours,
                    max_scan=max_scan,
                    dry_run=dry_run,
                )
                if res.get('finalized') or res.get('cancelled') or res.get('errors'):
                    logger.info("Reconcile pending payments tenant=%s: %s", tid, res)
                total_results.append({'tenant_id': str(tid), 'results': res})
        except Exception as exc:
            logger.error("reconcile_pending_payment_orders_periodic_task error for tenant %s: %s", tid, exc, exc_info=True)

    return {
        'status': 'COMPLETED',
        'tenants_processed': len(tenant_ids),
        'results': total_results,
    }


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.expire_overdue_memberships_periodic_task',
    max_retries=2,
    acks_late=True,
)
def expire_overdue_memberships_periodic_task(self, tenant_id: str = None, max_scan: int = 500, **kwargs) -> dict:
    """
    Periodic task to transition overdue ACTIVE memberships (end_date < today) to EXPIRED,
    expire active entitlements with ledger entries, and update member profile statuses.
    """
    from .services_memberships import MembershipLifecycleService

    if tenant_id:
        tenant_ids = [tenant_id]
    else:
        try:
            from apps.master.models import TenantDataSource
            tenant_ids = list(
                TenantDataSource.objects.using('default')
                .filter(status='ACTIVE')
                .values_list('tenant_id', flat=True)
            )
        except Exception:
            tenant_ids = []

    total_results = []
    for tid in tenant_ids:
        try:
            with tenant_database_context(tid) as db_alias:
                res = MembershipLifecycleService.expire_overdue_memberships(
                    db_alias=db_alias,
                    max_scan=max_scan,
                )
                if res.get('expired_memberships') or res.get('errors'):
                    logger.info("Expired overdue memberships tenant=%s: %s", tid, res)
                total_results.append({'tenant_id': str(tid), 'results': res})
        except Exception as exc:
            logger.error("expire_overdue_memberships_periodic_task error for tenant %s: %s", tid, exc, exc_info=True)

    return {
        'status': 'COMPLETED',
        'tenants_processed': len(tenant_ids),
        'results': total_results,
    }


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.send_membership_expiry_reminders_periodic_task',
    max_retries=2,
    acks_late=True,
)
def send_membership_expiry_reminders_periodic_task(self, tenant_id: str = None, **kwargs) -> dict:
    """
    Daily task (Universal Package Expiry policy): nudge members whose packages expire soon,
    on the lead days configured per tenant (MembershipPolicyConfig.expiry_reminder_days_before).
    In-app notification always; WhatsApp best-effort. Idempotent per membership + day bucket.
    """
    from .services_memberships import MembershipLifecycleService

    if tenant_id:
        tenant_ids = [tenant_id]
    else:
        try:
            from apps.master.models import TenantDataSource
            tenant_ids = list(
                TenantDataSource.objects.using('default')
                .filter(status='ACTIVE')
                .values_list('tenant_id', flat=True)
            )
        except Exception:
            tenant_ids = []

    total_results = []
    for tid in tenant_ids:
        try:
            with tenant_database_context(tid) as db_alias:
                res = MembershipLifecycleService.send_expiry_reminders(db_alias=db_alias)
                if res.get('notifications_created') or res.get('whatsapp_sent'):
                    logger.info("Membership expiry reminders tenant=%s: %s", tid, res)
                total_results.append({'tenant_id': str(tid), 'results': res})
        except Exception as exc:
            logger.error("send_membership_expiry_reminders_periodic_task error for tenant %s: %s", tid, exc, exc_info=True)

    return {
        'status': 'COMPLETED',
        'tenants_processed': len(tenant_ids),
        'results': total_results,
    }


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.timewatch_sync_punches_periodic_task',
    max_retries=0,
    ignore_result=True,
)
def timewatch_sync_punches_periodic_task(self, tenant_slug: str = 'sweat', **kwargs) -> dict:
    """
    Pull turnstile (TimeWatch) gate punches every minute so gate check-ins mark class
    attendance within ~1 minute (was a 10-minute cron). Same logic as the management command
    `timewatch_sync_punches`; a cache lock prevents two runs from overlapping.
    """
    import os
    from io import StringIO
    from django.core.management import call_command

    # Cross-process lock in Redis (Django's default cache is per-process).
    lock_key = f'timewatch_sync_punches_lock:{tenant_slug}'
    r = None
    try:
        import redis
        r = redis.Redis(host=os.getenv('REDIS_HOST', '127.0.0.1'), port=int(os.getenv('REDIS_PORT', 6379)),
                        db=0, socket_timeout=2.0)
        if not r.set(lock_key, '1', nx=True, ex=240):
            return {'status': 'SKIPPED_LOCKED'}
    except Exception as exc:
        logger.warning('[TIMEWATCH SYNC] Redis lock unavailable, running without it: %s', exc)
        r = None
    try:
        out = StringIO()
        call_command('timewatch_sync_punches', tenant=tenant_slug, days=1, stdout=out)
        summary = out.getvalue().strip()
        if 'new=0 ' not in summary:
            logger.info('[TIMEWATCH SYNC] %s', summary)
        return {'status': 'OK', 'summary': summary}
    except Exception as exc:
        logger.error('[TIMEWATCH SYNC] failed: %s', exc, exc_info=True)
        return {'status': 'ERROR', 'error': str(exc)}
    finally:
        if r is not None:
            try:
                r.delete(lock_key)
            except Exception:
                pass


@shared_task(name='apps.tenant_core.tasks.reassign_inactive_owner_leads_task', max_retries=1, acks_late=True)
def reassign_inactive_owner_leads_task(tenant_id: str = None, owner_id: str = None, **kwargs) -> dict:
    """Move open leads owned by inactive/deactivated staff to active reps (PulseCube records it).
    Called right after a staff account is deactivated (owner_id) and hourly for all tenants."""
    from .services_ops_automation import sweep_inactive_owner_leads
    if tenant_id:
        tenant_ids = [tenant_id]
    else:
        try:
            from apps.master.models import TenantDataSource
            tenant_ids = list(TenantDataSource.objects.using('default').filter(status='ACTIVE').values_list('tenant_id', flat=True))
        except Exception:
            tenant_ids = []
    out = {}
    for tid in tenant_ids:
        try:
            with tenant_database_context(str(tid)) as db_alias:
                out[str(tid)] = sweep_inactive_owner_leads(db_alias, only_owner_id=owner_id)
        except Exception as exc:
            logger.warning("Inactive-owner lead sweep failed for tenant %s: %s", tid, exc)
    return out


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.gate_health_periodic_task',
    max_retries=0,
    ignore_result=True,
)
def gate_health_periodic_task(self, tenant_slug: str = 'sweat', **kwargs) -> dict:
    """Every 2 min: PulseCube alert when a turnstile gate is offline > GATE_OFFLINE_ALERT_MIN."""
    from io import StringIO
    from django.core.management import call_command
    try:
        out = StringIO()
        call_command('gate_health', tenant=tenant_slug, stdout=out)
        return {'status': 'OK', 'summary': out.getvalue().strip()[:300]}
    except Exception as exc:
        logger.error('[GATE HEALTH] failed: %s', exc, exc_info=True)
        return {'status': 'ERROR', 'error': str(exc)[:300]}


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.trial_followthrough_periodic_task',
    max_retries=0,
    ignore_result=True,
)
def trial_followthrough_periodic_task(self, tenant_slug: str = 'sweat', **kwargs) -> dict:
    """Hourly: evening reminder to reps to mark today's trials, and next-day auto close-out
    (attended when the gate/attendance shows they came, otherwise no-show + rebook follow-up)."""
    from apps.master.models_tenant import Tenant
    from apps.tenant_core.context import tenant_database_context
    from config.routers import get_tenant_db_alias
    from apps.tenant_core import services_trial_followthrough as tf
    try:
        tenant = Tenant.objects.using('default').filter(slug=tenant_slug).first()
        if not tenant:
            return {'status': 'NO_TENANT'}
        with tenant_database_context(tenant.id):
            alias = get_tenant_db_alias()
            closed = tf.close_unmarked_trials(alias)
            closed.pop('items', None)
            reminded = tf.remind_unmarked_trials(alias)
        logger.info('[TRIAL FOLLOW-THROUGH] closed=%s reminded=%s', closed, reminded)
        return {'status': 'OK', 'closed': closed, 'reminded': reminded}
    except Exception as exc:
        logger.error('[TRIAL FOLLOW-THROUGH] failed: %s', exc, exc_info=True)
        return {'status': 'ERROR', 'error': str(exc)[:300]}


@shared_task(
    bind=True,
    name='apps.tenant_core.tasks.member_lead_merge_nightly_task',
    max_retries=0,
    ignore_result=True,
)
def member_lead_merge_nightly_task(self, tenant_slug: str = 'sweat', **kwargs) -> dict:
    """Nightly: keep one lead record per member (converted leads of the same member, and their closed
    leads, are merged into one). Open leads are never touched. Writes a JSON backup of every merge."""
    import io
    from django.core.management import call_command
    try:
        out = io.StringIO()
        call_command('merge_duplicate_leads', tenant=tenant_slug, scope='converted', stdout=out)
        tail = out.getvalue().strip().splitlines()[-1:] or ['']
        logger.info('[MEMBER LEAD MERGE] %s', tail[0])
        return {'status': 'OK', 'summary': tail[0][:300]}
    except Exception as exc:
        logger.error('[MEMBER LEAD MERGE] failed: %s', exc, exc_info=True)
        return {'status': 'ERROR', 'error': str(exc)[:300]}
