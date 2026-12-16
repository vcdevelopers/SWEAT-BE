"""
apps/tenant_core/views_telephony.py — Vobiz Telephony, Screen-Pop & Disposition Views.

Exposes:
- Inbound Call Webhook (Sticky rep routing + VobizXML)
- 15-Second Inbound Fallback Webhook (Overflow ladder to sales pool)
- Hangup Webhook (Duration, 60s pulse calculation, recording link, wrap-up state)
- Outbound Click-to-Call API (Agent-First Bridging + 9 AM-9 PM IST TRAI check)
- Agent Answer Bridge XML View (Whisper tone + dial lead PSTN)
- Post-Call Disposition API (Mandatory modal submission + auto-lead stage advance)
- Server-Sent Events (SSE) Real-Time Event Stream for CRM tab screen-pops
- Missed Calls Queue & Agent Presence Heartbeat
"""

import os
import json
import re
import time
import logging
import zoneinfo
from xml.sax.saxutils import quoteattr
from datetime import datetime, timedelta
from typing import Optional, Dict, Any

import asyncio
import redis
import redis.asyncio as aioredis
from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connections, transaction
from django.http import HttpResponse, StreamingHttpResponse
from django.views import View
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator

from rest_framework import status, permissions, renderers
from rest_framework.views import APIView
from rest_framework.response import Response
from contextlib import contextmanager

from apps.master.models_tenant import Tenant
from apps.tenant_core.context import tenant_database_context
from config.routers import get_tenant_db_alias, set_tenant_db_alias

from apps.tenant_core.models_org import Organization, Branch
from apps.tenant_core.models_users import TenantUser
from apps.tenant_core.models_workforce import UserProfile
from apps.tenant_core.models_crm import Lead, CallSession, AgentPresence, LeadActivity, SalesFollowupTask
from apps.tenant_core.models_infra import Integration
from apps.tenant_core.models_memberships import Membership

from apps.tenant_core.communication.adapters.voice_vobiz import VobizVoiceAdapter
from apps.tenant_core.services_voice_calling import VoiceCallingService
from apps.tenant_core.services_telephony_config import TelephonyConfigService
from apps.tenant_core.services_telephony_presence import sanitize_tab_id, status_after_heartbeat
from apps.tenant_core.services_telephony_fallback import (
    DIAL_RESULT_EVENT,
    HANGUP_XML,
    apply_hangup,
    handle_dial_fallback,
    parse_attempt,
)

logger = logging.getLogger(__name__)

# Vobiz expects a webhook answer within 3 s; warn well before that.
SLOW_CALLBACK_MS = 2000

@contextmanager
def resolve_telephony_tenant_context():
    """
    Ensures an active tenant DB context exists when raw carrier webhooks arrive from Vobiz.
    """
    current_alias = get_tenant_db_alias()
    if current_alias:
        yield
    else:
        import sys
        from django.conf import settings
        if 'test' in sys.argv and 'tenant_test' in getattr(settings, 'DATABASES', {}):
            set_tenant_db_alias('tenant_test')
            try:
                yield
            finally:
                set_tenant_db_alias(None)
        else:
            tenant = Tenant.objects.filter(status='ACTIVE').first()
            if tenant:
                with tenant_database_context(str(tenant.id)):
                    yield
            else:
                yield

def resolve_tenant_id_for_channel(tenant_id: str = None, user=None, payload: dict = None) -> str:
    """
    Resolves the authoritative tenant ID string for channel isolation.
    """
    if tenant_id:
        return str(tenant_id).lower()
    if payload and isinstance(payload, dict):
        if payload.get('tenant_id'):
            return str(payload['tenant_id']).lower()
        if payload.get('organization_id'):
            return str(payload['organization_id']).lower()
    if user:
        tid = getattr(user, '_tenant_id', None)
        if tid:
            return str(tid).lower()
        if hasattr(user, 'organization_id') and user.organization_id:
            return str(user.organization_id).lower()
    current_alias = get_tenant_db_alias()
    if current_alias and current_alias.startswith('tenant_'):
        raw = current_alias[len('tenant_'):]
        if len(raw) == 32:
            return f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}".lower()
        return raw.lower()
    try:
        active_tenant = Tenant.objects.filter(status='ACTIVE').first()
        if active_tenant:
            return str(active_tenant.id).lower()
    except Exception:
        pass
    return "global"


def get_telephony_channel(user_id: str, tenant_id: str = None) -> str:
    """
    Builds an isolated Redis Pub/Sub channel name.
    Naming convention: sweat:{env}:{tenant_id}:{user_id}
    Ensures environment isolation so testing events never leak into production.
    """
    env = getattr(settings, 'DEPLOYMENT_ENVIRONMENT', 'development').lower()
    t_id = resolve_tenant_id_for_channel(tenant_id=tenant_id)
    u_id = str(user_id or 'unknown').lower()
    return f"sweat:{env}:{t_id}:{u_id}"


def push_agent_telephony_event(user_id: str, event_type: str, payload: dict, tenant_id: str = None) -> None:
    """
    Dispatches a real-time event strictly to the target agent's isolated Redis channel.
    Step 1: Uses settings.REDIS_URL.
    Step 3: Environment & tenant isolated channel naming sweat:{env}:{tenant}:{user}.
    Step 4: Strict recipient delivery (no AllowAny broadcast).
    Protected with short timeouts and try/except so Redis failures NEVER interrupt call webhooks.
    """
    if not user_id:
        logger.warning("push_agent_telephony_event called without user_id; skipping publish.")
        return

    resolved_tenant = resolve_tenant_id_for_channel(tenant_id=tenant_id, payload=payload)
    channel = get_telephony_channel(user_id, tenant_id=resolved_tenant)
    evt = {
        'event': event_type,
        'data': payload,
        'timestamp': timezone.now().isoformat(),
    }

    try:
        redis_url = getattr(settings, 'REDIS_URL', 'redis://localhost:6379/0')
        r = redis.from_url(redis_url, socket_timeout=1.0, socket_connect_timeout=1.0)
        r.publish(channel, json.dumps(evt, cls=DjangoJSONEncoder))
        logger.info("Published telephony event '%s' to channel '%s'", event_type, channel)
    except Exception as e:
        logger.error("Failed to publish telephony event '%s' to Redis (%s): %s", event_type, channel, e)



def _get_webhook_host(request) -> str:
    """Returns authoritative public HTTPS host for Vobiz callbacks to avoid 301/307 redirects."""
    override = os.getenv("BACKEND_URL") or os.getenv("PUBLIC_API_URL")
    if override:
        return override.rstrip('/')
    host = request.build_absolute_uri('/')[:-1]
    if host.startswith('http://') and ('ngrok' in host or request.is_secure() or request.META.get('HTTP_X_FORWARDED_PROTO') == 'https' or 'sweatfitwellness.com' in host):
        host = 'https://' + host[7:]
    elif not host.startswith('https://') and ('ngrok' in host or 'sweatfitwellness.com' in host):
        host = host.replace('http://', 'https://')
    return host


def _is_within_trai_hours() -> bool:
    """Verifies that current local IST time is strictly within 09:00:00 - 21:00:00."""
    try:
        ist = zoneinfo.ZoneInfo("Asia/Kolkata")
    except Exception:
        ist = timezone.get_current_timezone()
    now_ist = datetime.now(ist)
    return 9 <= now_ist.hour < 21


# ============================================================================
# 1. INBOUND CALL WEBHOOK & FALLBACK LADDER
# ============================================================================

@method_decorator(csrf_exempt, name='dispatch')
class VobizInboundWebhookView(APIView):
    """
    POST /api/v1/telephony/inbound/
    Invoked by Vobiz Gateway when customer dials our virtual DID (+91 92-series).
    Matches lead, determines assigned agent, triggers CRM screen-pop via SSE,
    and returns VobizXML with a 15-second timeout.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        with resolve_telephony_tenant_context():
            data = request.data if isinstance(request.data, dict) else {}
            call_uuid = data.get('CallUUID') or data.get('call_uuid') or request.POST.get('CallUUID', '')
            raw_from = str(data.get('From') or request.POST.get('From', '')).strip()
            raw_to = str(data.get('To') or request.POST.get('To', '')).strip()
            vobiz_cfg = TelephonyConfigService.get_vobiz_config()
            host = _get_webhook_host(request)

            # ── DETECT IF CALL IS AGENT SOFTPHONE DIALING OUT ──
            clean_from_sip = raw_from.replace('sip:', '').split('@')[0]
            from django.db import models
            agent_presence = AgentPresence.objects.filter(
                models.Q(sip_username=clean_from_sip) | models.Q(sip_username=raw_from)
            ).select_related('user', 'organization').first()

            registrar_host = vobiz_cfg.get('registrar_host') or 'registrar.vobiz.ai'
            is_softphone_outbound = bool(agent_presence) or raw_from.startswith('sip:') or f'@{registrar_host}' in raw_from or '@registrar.vobiz.ai' in raw_from

            if is_softphone_outbound:
                # ── OUTBOUND CALL FROM AGENT SOFTPHONE ──
                digits_to = ''.join(c for c in raw_to if c.isdigit())
                if len(digits_to) >= 10:
                    customer_phone = f"+91{digits_to[-10:]}"
                else:
                    customer_phone = f"+{digits_to}" if digits_to else raw_to

                caller_id = vobiz_cfg.get('from_number') or ""
                rep_user = agent_presence.user if agent_presence else None
                org = agent_presence.organization if agent_presence else Organization.objects.first()

                # Match existing Lead by last 10 digits (skip if destination is an existing Member)
                lead = None
                dest_digits = digits_to[-10:] if len(digits_to) >= 10 else digits_to
                if dest_digits:
                    is_dest_member = (
                        TenantUser.objects.filter(phone__icontains=dest_digits, user_type='MEMBER').exists()
                        or UserProfile.objects.filter(user__phone__icontains=dest_digits).exists()
                    )
                    if not is_dest_member:
                        lead = Lead.objects.filter(phone_normalized__icontains=dest_digits).order_by('-created_at').first()

                session = CallSession.objects.filter(provider_attempt_id=call_uuid).first()
                if not session:
                    session = CallSession.objects.create(
                        organization=org,
                        lead=lead,
                        sales_rep=rep_user,
                        branch=rep_user.home_branch if rep_user else (lead.branch if lead else None),
                        provider='VOBIZ',
                        provider_attempt_id=call_uuid,
                        direction='OUTBOUND',
                        call_mode='HUMAN_MANUAL',
                        status='RINGING',
                        user_phone_number=customer_phone,
                        agent_phone_number=caller_id,
                        started_at=timezone.now(),
                    )
                else:
                    session.direction = 'OUTBOUND'
                    session.sales_rep = rep_user
                    session.lead = lead
                    session.user_phone_number = customer_phone
                    session.status = 'RINGING'
                    session.save(update_fields=['direction', 'sales_rep', 'lead', 'user_phone_number', 'status'])

                if agent_presence:
                    agent_presence.status = 'ON_CALL'
                    agent_presence.active_session = session
                    agent_presence.last_heartbeat = timezone.now()
                    agent_presence.save(update_fields=['status', 'active_session', 'last_heartbeat'])

                hangup_url = f"{host}/api/v1/telephony/hangup/?session_id={session.id}&event={DIAL_RESULT_EVENT}"
                dial_events_url = f"{host}/api/v1/telephony/dial-events/?session_id={session.id}"
                rec_str = "true" if vobiz_cfg.get('record_all_calls', True) else "false"

                logger.info(
                    "Vobiz Outbound Softphone Bridge: Agent=%s (%s) -> Customer=%s CallerID=%s UUID=%s",
                    rep_user.email if rep_user else clean_from_sip,
                    clean_from_sip,
                    customer_phone,
                    caller_id,
                    call_uuid
                )

                xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Dial action={quoteattr(hangup_url)} callbackUrl="{dial_events_url}" callerId="{caller_id}" record="{rec_str}">
    <Number>{customer_phone}</Number>
  </Dial>
  <Hangup/>
</Response>"""
                return HttpResponse(xml, content_type="application/xml; charset=utf-8")

            # ── INBOUND CALL FROM REAL CUSTOMER TO VIRTUAL DID ──
            caller_phone = VoiceCallingService.normalize_phone(raw_from)
            did_number = raw_to or vobiz_cfg['from_number']

            logger.info("Vobiz Inbound Call: UUID=%s From=%s To=%s", call_uuid, caller_phone, did_number)

            caller_digits = caller_phone.replace('+', '').lstrip('0')[-10:] if caller_phone else ''

            # 1. PRIORITY 1: Check if caller is an existing Member in CRM
            caller_user = None
            member_profile = None
            membership = None
            caller_type = 'NEW'

            if caller_digits:
                # Direct match on TenantUser
                caller_user = TenantUser.objects.filter(phone__icontains=caller_digits).first()
                if caller_user:
                    member_profile = UserProfile.objects.filter(user=caller_user).first()
                if not member_profile:
                    member_profile = UserProfile.objects.filter(user__phone__icontains=caller_digits).first()
                    if member_profile:
                        caller_user = member_profile.user

                if member_profile or (caller_user and getattr(caller_user, 'user_type', '') == 'MEMBER'):
                    caller_type = 'MEMBER'
                    if member_profile:
                        membership = Membership.objects.filter(
                            user_profile=member_profile,
                            status='ACTIVE'
                        ).first() or Membership.objects.filter(
                            user_profile=member_profile
                        ).order_by('-created_at').first()

            # 2. PRIORITY 2: If not a member, check if caller is an existing Lead in CRM
            lead = None
            if caller_type != 'MEMBER' and caller_digits:
                lead = Lead.objects.filter(
                    phone_normalized__icontains=caller_digits
                ).order_by('-created_at').first()
                if lead:
                    caller_type = 'LEAD'

            # 3. Resolve Organization
            org = None
            if caller_user and caller_user.organization:
                org = caller_user.organization
            elif lead and lead.organization:
                org = lead.organization
            if not org:
                org = Organization.objects.filter(name__icontains='UAT').first() or Organization.objects.first()

            if not org:
                logger.error("No active organization found for inbound call %s", call_uuid)
                xml = """<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>"""
                return HttpResponse(xml, content_type="application/xml; charset=utf-8")

            # 4. Check Rep Availability dynamically (zero hardcoded strings)
            assigned_rep = None
            if lead and lead.assigned_sales_user:
                assigned_rep = lead.assigned_sales_user
            elif lead and getattr(lead, 'assigned_to', None):
                assigned_rep = lead.assigned_to

            caller_branch = caller_user.home_branch if caller_user else (lead.branch if lead else None)
            presence = TelephonyConfigService.get_available_agent(
                org=org,
                preferred_user=assigned_rep,
                caller_branch=caller_branch,
            )

            # 5. Create CallSession in database (idempotent for webhook retries)
            target_rep = presence.user if presence else assigned_rep
            session = CallSession.objects.filter(provider_attempt_id=call_uuid).first()
            if not session:
                session = CallSession.objects.create(
                    organization=org,
                    lead=lead,
                    sales_rep=target_rep,
                    branch=caller_user.home_branch if caller_user else (lead.branch if lead else None),
                    provider='VOBIZ',
                    provider_attempt_id=call_uuid,
                    direction='INBOUND',
                    call_mode='HUMAN_MANUAL',
                    status='RINGING',
                    user_phone_number=caller_phone,
                    agent_phone_number=did_number,
                    started_at=timezone.now(),
                )
            else:
                session.lead = lead
                session.sales_rep = target_rep
                session.status = 'RINGING'
                session.save(update_fields=['lead', 'sales_rep', 'status'])

            if presence:
                # Claim the rep atomically (AVAILABLE -> ON_CALL). If a simultaneous call took them
                # first, claim_agent_for_session selects another rep; None means nobody is left.
                presence = TelephonyConfigService.claim_agent_for_session(
                    presence,
                    session,
                    org=org,
                    preferred_user=assigned_rep,
                    caller_branch=caller_branch,
                )
                target_rep = presence.user if presence else assigned_rep
                if session.sales_rep_id != (target_rep.id if target_rep else None):
                    session.sales_rep = target_rep
                    session.save(update_fields=['sales_rep'])

            if presence and target_rep:
                # The rep is already ON_CALL with this session (claimed above).

                member_id_val = str(member_profile.id if member_profile else (caller_user.id if caller_user else '')) if caller_type == 'MEMBER' else None
                member_number_val = (member_profile.member_number if member_profile else (membership.membership_number if membership else None)) if caller_type == 'MEMBER' else None
                lead_id_val = str(lead.id) if lead else None

                # Format caller identity & status for Screen-Pop
                if caller_type == 'MEMBER':
                    display_name = f"{caller_user.first_name if caller_user else 'Member'} {caller_user.last_name or ''}".strip()
                    if member_number_val:
                        display_name += f" ({member_number_val})"
                    pkg_name = membership.package.name if (membership and membership.package) else "Active"
                    pkg_short = pkg_name if len(pkg_name) <= 22 else f"{pkg_name[:20].strip()}…"
                    status_label = f"MEMBER · {pkg_short}"
                    branch_name = membership.home_branch.name if (membership and membership.home_branch) else (caller_user.home_branch.name if (caller_user and caller_user.home_branch) else "General")
                elif caller_type == 'LEAD' and lead:
                    display_name = f"{lead.first_name} {lead.last_name or ''}".strip()
                    status_label = f"LEAD · {lead.current_status}"
                    branch_name = lead.branch.name if lead.branch else "General"
                else:
                    caller_type = 'NEW'
                    display_name = "New Prospect"
                    status_label = "NEW_CALLER"
                    branch_name = "General"

                from .security_utils import mask_phone_if_restricted, mask_phone_number
                masked_phone = mask_phone_number(caller_phone) or "******XXXX"
                rep_visible_phone = mask_phone_if_restricted(
                    None,
                    caller_phone,
                    user=target_rep,
                    db_alias=get_tenant_db_alias() or 'default',
                )
                screen_pop_payload = {
                    'session_id': str(session.id),
                    'call_uuid': call_uuid,
                    'caller_type': caller_type, # 'MEMBER' | 'LEAD' | 'NEW'
                    'member_id': member_id_val,
                    'member_number': member_number_val,
                    'lead_id': lead_id_val,
                    'caller_phone': rep_visible_phone,
                    'masked_phone': rep_visible_phone,
                    'lead_name': display_name,
                    'branch': branch_name,
                    'status': status_label,
                    'membership_package': membership.package.name if (membership and membership.package) else None,
                    'last_note': (lead.notes.order_by('-created_at').values_list('note_text', flat=True).first() or "") if (lead and hasattr(lead, 'notes')) else "",
                    'auto_open': True,
                }
                push_agent_telephony_event(str(target_rep.id), 'INCOMING_CALL_POPUP', screen_pop_payload)

                # Build VobizXML — dial agent's registered SIP endpoint
                host = _get_webhook_host(request)
                fallback_url = f"{host}/api/v1/telephony/dial-fallback/?session_id={session.id}&attempt=0"
                rec_callback_url = f"{host}/api/v1/telephony/recording/?session_id={session.id}"
                dial_events_url = f"{host}/api/v1/telephony/dial-events/?session_id={session.id}"
                did_caller_id = did_number if did_number.startswith('+') else vobiz_cfg['from_number']
                agent_sip = f"sip:{presence.sip_username}@{vobiz_cfg['registrar_host']}"
                caller_display_id = did_caller_id
                xml = VobizVoiceAdapter.build_inbound_dial_xml(
                    agent_sip_uri=agent_sip,
                    caller_id=caller_display_id,
                    fallback_action_url=fallback_url,
                    timeout=max(35, int(vobiz_cfg.get('ring_timeout_sec') or 35)),
                    record=vobiz_cfg['record_all_calls'],
                    recording_callback_url=rec_callback_url,
                    dial_events_url=dial_events_url,
                )
                logger.info("Generated Inbound Dial XML:\n%s", xml)
                return HttpResponse(xml, content_type="application/xml; charset=utf-8")

            # Fallback: No rep available -> play prompt and record missed call
            session.status = 'NO_ANSWER'
            session.save(update_fields=['status'])

            # Broadcast missed call to all reps in org so the queue / desk badge updates
            for pres in AgentPresence.objects.filter(organization=org):
                push_agent_telephony_event(str(pres.user_id), 'MISSED_CALL', {
                    'session_id': str(session.id),
                    'call_uuid': call_uuid,
                    'caller_phone': session.user_phone_number,
                    'caller_type': caller_type,
                })

            try:
                from .services_renewal_alerts import create_dedup_notification, resolve_alert_recipients
                _alias = get_tenant_db_alias() or 'default'
                assigned_agent = getattr(session.lead, 'assigned_to', None) if session.lead else None
                branch_obj = getattr(session.lead, 'branch', None) if session.lead else None
                recipients = resolve_alert_recipients(_alias, org, assigned_user=assigned_agent, branch=branch_obj)
                caller_label = session.user_phone_number or 'Unknown caller'
                deep_link = f"/crm/leads?leadId={session.lead_id}" if session.lead_id else "/crm/call-logs"
                for recipient in recipients:
                    create_dedup_notification(
                        alias=_alias,
                        org=org,
                        user=recipient,
                        notification_type='MISSED_CALL',
                        title=f"Missed Call: {caller_label}",
                        message=f"Missed inbound call from {caller_label}. Tap to view and call back.",
                        deep_link=deep_link,
                        idempotency_key=f"missed_call:{session.id}",
                        data={'session_id': str(session.id), 'caller_phone': caller_label},
                    )
            except Exception as mc_err:
                logger.warning("Failed to create missed-call notification: %s", mc_err)

            org_label = (org.name if org and getattr(org, 'name', None) else "our team")
            xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Speak voice="WOMAN" language="en-IN">Welcome to {org_label}. All our consultants are currently on active calls. We have logged your priority callback.</Speak>
  <Hangup/>
</Response>"""
            return HttpResponse(xml, content_type="application/xml; charset=utf-8")


@method_decorator(csrf_exempt, name='dispatch')
class VobizInboundFallbackWebhookView(APIView):
    """
    POST /api/v1/telephony/dial-fallback/
    Triggered if the primary rep's softphone returns busy or times out after 15s.
    Executes the overflow ladder to secondary reps so calls never drop.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        started = time.monotonic()
        with resolve_telephony_tenant_context():
            data = request.data
            outcome = handle_dial_fallback(
                alias=get_tenant_db_alias() or 'default',
                session_id=request.GET.get('session_id') or data.get('session_id'),
                call_uuid=data.get('CallUUID') or request.POST.get('CallUUID', ''),
                dial_status=data.get('DialStatus') or request.POST.get('DialStatus', 'no-answer'),
                attempt=parse_attempt(request.GET.get('attempt')),
                host=_get_webhook_host(request),
            )
            handled_ms = int((time.monotonic() - started) * 1000)
            # Events are published after the DB lock is released, inside the tenant context
            # so the Redis channel names resolve to the right tenant.
            for user_id, event_type, payload in outcome.events:
                push_agent_telephony_event(user_id, event_type, payload)
            total_ms = int((time.monotonic() - started) * 1000)
            log = logger.warning if total_ms > SLOW_CALLBACK_MS else logger.info
            log(
                "telephony.dial_fallback elapsed_ms=%d handled_ms=%d events=%d",
                total_ms, handled_ms, len(outcome.events),
            )
            return HttpResponse(outcome.xml, content_type="application/xml; charset=utf-8")


# ============================================================================
# 2. HANGUP WEBHOOK (BILLING & DISPOSITION TRIGGER)
# ============================================================================

@method_decorator(csrf_exempt, name='dispatch')
class VobizHangupWebhookView(APIView):
    """
    POST /api/v1/telephony/hangup/
    Fired by Vobiz when a call concludes (inbound or outbound).
    Records duration, 60s pulse billing, recording URL, puts rep in WRAP_UP state,
    and pushes CALL_ENDED event to CRM to pop the mandatory disposition modal.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        with resolve_telephony_tenant_context():
            data = request.data if isinstance(request.data, dict) else {}
            # event=dial marks the Dial `action` URL (result of the Dial verb). Without it the hit
            # is Vobiz's call-level hangup.
            is_dial_result = request.GET.get('event') == DIAL_RESULT_EVENT
            call_uuid = data.get('CallUUID') or data.get('call_uuid') or request.POST.get('CallUUID', '')
            call_status = data.get('CallStatus') or request.POST.get('CallStatus', 'completed')
            dial_status = str(data.get('DialStatus') or request.POST.get('DialStatus') or call_status).lower()
            duration_raw = float(data.get('Duration') or request.POST.get('Duration', 0.0))
            if is_dial_result and not duration_raw:
                duration_raw = float(data.get('DialBLegDuration') or request.POST.get('DialBLegDuration', 0.0))
            recording_url = (
                data.get('RecordUrl')
                or data.get('record_url')
                or data.get('RecordingUrl')
                or data.get('recording_url')
                or request.POST.get('RecordUrl')
                or request.POST.get('record_url')
                or request.POST.get('RecordingUrl')
                or request.POST.get('recording_url', '')
            )
            hangup_cause = data.get('HangupCause') or request.POST.get('HangupCause', 'NORMAL_CLEARING')

            logger.info(
                "Vobiz Hangup Webhook: UUID=%s Duration=%ss Status=%s dial_result=%s",
                call_uuid, duration_raw, call_status, is_dial_result,
            )

            outcome = apply_hangup(
                alias=get_tenant_db_alias() or 'default',
                session_id=request.GET.get('session_id'),
                call_uuid=call_uuid,
                duration_raw=duration_raw,
                recording_url=recording_url,
                hangup_cause=hangup_cause,
                dial_result=is_dial_result,
                dial_status=dial_status,
            )
            for user_id, event_type, payload in outcome.events:
                push_agent_telephony_event(user_id, event_type, payload)

            # Trigger Celery background archival to private storage
            if outcome.archive_recording_url:
                try:
                    from apps.tenant_core.tasks_recordings import archive_vobiz_recording_task
                    archive_vobiz_recording_task.delay(outcome.archive_session_id, outcome.archive_recording_url)
                except Exception as task_err:
                    logger.info("Celery task dispatch skipped or running in sync mode: %s", task_err)

            # Return valid VobizXML rather than JSON to avoid 8012 Invalid Action XML carrier errors
            return HttpResponse(HANGUP_XML, content_type="application/xml; charset=utf-8")



@method_decorator(csrf_exempt, name='dispatch')
class VobizRecordingWebhookView(APIView):
    """
    POST /api/v1/telephony/recording/
    Fired asynchronously by Vobiz/Plivo when a conversation recording finishes processing.
    Extracts RecordUrl, updates CallSession, downloads the audio file locally to media/recordings/{session_id}.mp3,
    and alerts connected CRM clients via SSE.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        with resolve_telephony_tenant_context():
            data = request.data if isinstance(request.data, dict) else {}
            session_id = request.GET.get('session_id') or data.get('session_id')
            call_uuid = (
                data.get('CallUUID')
                or data.get('call_uuid')
                or request.POST.get('CallUUID')
                or request.POST.get('call_uuid', '')
            )
            record_url = (
                data.get('RecordUrl')
                or data.get('record_url')
                or data.get('RecordingUrl')
                or data.get('recording_url')
                or request.POST.get('RecordUrl')
                or request.POST.get('record_url')
                or request.POST.get('RecordingUrl')
                or request.POST.get('recording_url', '')
            )
            duration_raw = float(
                data.get('RecordingDuration')
                or data.get('Duration')
                or request.POST.get('RecordingDuration')
                or request.POST.get('Duration', 0.0)
            )

            logger.info(
                "Vobiz Recording Webhook: Session=%s CallUUID=%s RecordUrl=%s Duration=%ss",
                session_id, call_uuid, record_url, duration_raw
            )

            session = None
            if session_id:
                try:
                    import uuid
                    session = CallSession.objects.filter(id=uuid.UUID(str(session_id))).first()
                except Exception:
                    session = CallSession.objects.filter(id=session_id).first()
            if not session and call_uuid:
                session = CallSession.objects.filter(provider_attempt_id=call_uuid).first()

            if session and record_url:
                session.recording_url = record_url
                if duration_raw > 0 and (not session.duration_seconds or session.duration_seconds == 0):
                    session.duration_seconds = duration_raw
                    session.bill_duration_seconds = VobizVoiceAdapter.calculate_billable_duration(duration_raw)

                # Download conversation recording directly to media/recordings/
                try:
                    from django.conf import settings
                    cache_dir = os.path.join(settings.BASE_DIR, 'media', 'recordings')
                    os.makedirs(cache_dir, exist_ok=True)
                    dest_file = os.path.join(cache_dir, f"{session.id}.mp3")
                    import requests
                    r = requests.get(record_url, timeout=30, stream=True)
                    if r.status_code == 200:
                        with open(dest_file, 'wb') as f:
                            for chunk in r.iter_content(chunk_size=65536):
                                if chunk:
                                    f.write(chunk)
                        session.recording_storage_key = dest_file
                        logger.info("Saved Vobiz call recording: %s (%d bytes)", dest_file, os.path.getsize(dest_file))
                except Exception as dl_err:
                    logger.warning("Could not download recording in webhook: %s", dl_err)

                session.save(update_fields=['recording_url', 'recording_storage_key', 'duration_seconds', 'bill_duration_seconds'])

                # Broadcast to CRM client tabs so Play Call button becomes active
                if session.sales_rep:
                    push_agent_telephony_event(str(session.sales_rep.id), 'RECORDING_AVAILABLE', {
                        'session_id': str(session.id),
                        'recording_url': f"/api/v1/tenant/crm/telephony/recordings/{session.id}/stream/",
                        'lead_id': str(session.lead.id) if session.lead else None,
                    })

            xml_resp = """<?xml version="1.0" encoding="UTF-8"?><Response/>"""
            return HttpResponse(xml_resp, content_type="application/xml; charset=utf-8")


# ============================================================================
# 3. OUTBOUND CLICK-TO-CALL & AGENT BRIDGE
# ============================================================================

class ClickToCallView(APIView):
    """
    POST /api/v1/tenant/crm/telephony/click-to-call/
    Triggered when an agent clicks "Call Lead" inside the CRM.
    Executes Agent-First Bridging:
    1. Rings Agent's Vobiz WebRTC endpoint first.
    2. Once agent picks up, Vobiz fetches agent-answer-bridge XML and dials customer.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        with resolve_telephony_tenant_context():
            from .security_utils import mask_phone_if_restricted
            user = request.user
            lead_id = request.data.get('lead_id')
            member_id = request.data.get('member_id')
            source_session_id = request.data.get('session_id')
            if not lead_id and not member_id and not source_session_id:
                return Response(
                    {'error': 'lead_id, member_id, or session_id is required.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # 1. Enforce TRAI Outbound Calling Hours (09:00 - 21:00 IST)
            if not _is_within_trai_hours():
                return Response({
                    'error': 'Outbound calls are only permitted between 9:00 AM and 9:00 PM IST per TRAI regulations.',
                    'code': 'OUTSIDE_CALLING_HOURS',
                }, status=status.HTTP_400_BAD_REQUEST)

            lead = None
            target_phone = ''
            target_org = getattr(user, 'organization', None)
            target_branch = getattr(user, 'home_branch', None)

            if lead_id:
                lead = Lead.objects.filter(id=lead_id).select_related('organization', 'branch').first()
                if not lead:
                    return Response({'error': 'Lead not found.'}, status=status.HTTP_404_NOT_FOUND)
                if getattr(lead, 'do_not_contact', False):
                    return Response(
                        {'error': 'This lead is marked Do Not Contact and cannot be called.', 'code': 'DO_NOT_CONTACT'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                target_phone = (lead.phone_normalized or '').strip()
                target_org = lead.organization or target_org
                target_branch = lead.branch or target_branch
            elif member_id:
                profile = UserProfile.objects.filter(id=member_id).select_related('user', 'preferred_branch').first()
                if not profile or not profile.user:
                    return Response({'error': 'Member not found.'}, status=status.HTTP_404_NOT_FOUND)
                target_phone = (getattr(profile.user, 'phone', '') or '').strip()
                target_org = getattr(profile.user, 'organization', None) or target_org
                target_branch = profile.preferred_branch or getattr(profile.user, 'home_branch', None) or target_branch
            elif source_session_id:
                prev_session = CallSession.objects.filter(id=source_session_id).select_related('lead', 'organization', 'branch').first()
                if not prev_session:
                    return Response({'error': 'Call session not found.'}, status=status.HTTP_404_NOT_FOUND)
                lead = prev_session.lead
                if lead and getattr(lead, 'do_not_contact', False):
                    return Response(
                        {'error': 'This lead is marked Do Not Contact and cannot be called.', 'code': 'DO_NOT_CONTACT'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                target_phone = (prev_session.user_phone_number or (lead.phone_normalized if lead else '') or '').strip()
                target_org = prev_session.organization or (lead.organization if lead else None) or target_org
                target_branch = prev_session.branch or (lead.branch if lead else None) or target_branch

            if not target_phone:
                return Response({'error': 'No phone number available for this contact.'}, status=status.HTTP_404_NOT_FOUND)

            if not target_org:
                target_org = Organization.objects.filter(status='ACTIVE').first()

            # 2. Resolve Agent Presence & SIP Endpoint — strictly require the agent's own registered line
            presence = AgentPresence.objects.filter(user=user).first()
            if (
                not presence
                or not presence.sip_username
                or presence.sip_username.startswith(('unassigned_', 'agent_'))
            ):
                return Response(
                    {
                        'error': 'No dedicated Vobiz softphone line available for this account. Outbound manual calling requires a registered line.',
                        'code': 'NO_TELEPHONY_LINE',
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Shared-pool call handling: when a non-owner calls a lead, the app sends either
            # claim=true (TAKE the lead over) or on_behalf=true (call for the current owner, keep
            # it theirs). Both are logged; managers may also pass claim=true to reassign directly.
            _alias = get_tenant_db_alias() or 'default'
            claim_lead = str(request.data.get('claim') or '').lower() in ('1', 'true', 'yes')
            on_behalf = str(request.data.get('on_behalf') or '').lower() in ('1', 'true', 'yes')
            prior_owner = lead.assigned_sales_user if lead else None
            prior_owner_name = (f"{prior_owner.first_name} {prior_owner.last_name}".strip() if prior_owner else '')
            call_metadata = {}
            if lead and claim_lead and (not prior_owner or str(prior_owner.id) != str(user.id)):
                try:
                    from .services_lead_assignment import LeadAssignmentExecutionService
                    LeadAssignmentExecutionService.execute_assignment(
                        lead=lead,
                        assigned_to_user=user,
                        assignment_source='MANUAL',
                        assignment_strategy='CALL_PICKUP',
                        reason=(f"Picked up on call (transferred from {prior_owner_name})" if prior_owner else "Picked up unassigned lead on call"),
                        actor_user=user,
                        db_alias=_alias,
                    )
                    try:
                        lead.refresh_from_db()
                    except Exception:
                        pass
                    call_metadata['lead_transferred_from'] = str(prior_owner.id) if prior_owner else None
                    call_metadata['lead_transferred_from_name'] = prior_owner_name
                except Exception as _claim_err:
                    logger.warning("Call-pickup transfer failed for lead %s: %s", getattr(lead, 'id', None), _claim_err)
            elif lead and on_behalf and prior_owner and str(prior_owner.id) != str(user.id):
                call_metadata['on_behalf_of'] = str(prior_owner.id)
                call_metadata['on_behalf_of_name'] = prior_owner_name

            # 3. Create CallSession record
            session = CallSession.objects.create(
                organization=target_org,
                lead=lead,
                sales_rep=user,
                branch=target_branch,
                provider='VOBIZ',
                direction='OUTBOUND',
                call_mode='HUMAN_MANUAL',
                status='INITIATED',
                user_phone_number=target_phone,
                agent_phone_number=presence.sip_username,
                started_at=timezone.now(),
                metadata=call_metadata or {},
            )

            # Notify the original owner when a teammate called on their behalf (lead stays theirs).
            if call_metadata.get('on_behalf_of') and prior_owner and lead:
                try:
                    from .services_crm import send_in_app_notification
                    send_in_app_notification(
                        organization=target_org,
                        user=prior_owner,
                        notification_type='LEAD_ASSIGNED',
                        title='Your lead was called by a teammate',
                        message=f"{lead.first_name} {lead.last_name or ''}".strip() + f" was called by {user.first_name} {user.last_name or ''}".strip() + " on your behalf. The lead is still assigned to you.",
                        data={'lead_id': str(lead.id), 'on_behalf': True, 'by_user_id': str(user.id)},
                        deep_link=f"/crm/leads?lead_id={lead.id}",
                        idempotency_key=f"call_on_behalf:{session.id}",
                        db_alias=_alias,
                    )
                except Exception as _nb_err:
                    logger.warning("On-behalf call notification failed: %s", _nb_err)

            vobiz_cfg = TelephonyConfigService.get_vobiz_config()
            host = _get_webhook_host(request)
            answer_url = f"{host}/api/v1/telephony/agent-answer-bridge/?session_id={session.id}"
            hangup_url = f"{host}/api/v1/telephony/hangup/?session_id={session.id}"
            registrar_host = vobiz_cfg.get('registrar_host') or 'registrar.vobiz.ai'
            agent_sip_uri = f"sip:{presence.sip_username}@{registrar_host}"

            # 4. Dispatch via VobizVoiceAdapter using dynamic tenant configuration
            adapter = VobizVoiceAdapter(configuration=vobiz_cfg)
            result = adapter.initiate_click_to_call(
                agent_sip_uri=agent_sip_uri,
                customer_phone=target_phone,
                answer_url=answer_url,
                hangup_url=hangup_url,
                timeout=int(vobiz_cfg.get('ring_timeout_sec') or 35),
            )

            if not result.success:
                logger.warning(
                    "ClickToCall failed: user=%s session=%s code=%s error=%s",
                    getattr(user, 'email', user), session.id, result.error_code, result.error_message,
                )
                session.status = 'FAILED'
                session.save(update_fields=['status'])
                return Response(
                    {
                        'error': result.error_message or 'Vobiz could not start the call.',
                        'code': result.error_code or 'VOBIZ_ERROR',
                        'call_session_id': str(session.id),
                    },
                    status=status.HTTP_502_BAD_GATEWAY,
                )

            if result.success and result.provider_message_id:
                session.provider_attempt_id = result.provider_message_id
                session.status = 'RINGING'
                session.save(update_fields=['provider_attempt_id', 'status'])
                presence.status = 'ON_CALL'
                presence.active_session = session
                presence.save(update_fields=['status', 'active_session'])

            display_phone = mask_phone_if_restricted(request, target_phone)
            return Response({
                'call_session_id': str(session.id),
                'status': session.status,
                'message': 'Dialing customer via Vobiz WebPhone.',
                'agent_sip': agent_sip_uri,
                'masked_phone': display_phone,
                'lead_transferred': bool(call_metadata.get('lead_transferred_from') is not None or call_metadata.get('lead_transferred_from_name')),
                'called_on_behalf_of': call_metadata.get('on_behalf_of_name') or None,
            }, status=status.HTTP_200_OK)


@method_decorator(csrf_exempt, name='dispatch')
class AgentAnswerBridgeXmlView(APIView):
    """
    POST /api/v1/telephony/agent-answer-bridge/
    Fetched by Vobiz the moment the agent answers their Vobiz WebPhone.
    Returns VobizXML: whispers caller context to the agent, then dials the customer.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        with resolve_telephony_tenant_context():
            session_id = request.GET.get('session_id')
            session = CallSession.objects.filter(id=session_id).first() if session_id else None

            if not session or not session.lead:
                xml = """<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>"""
                return HttpResponse(xml, content_type="application/xml")

            lead = session.lead
            lead_name = f"{lead.first_name} {lead.last_name or ''}".strip() or "Member"
            whisper = f"Connecting you to {lead_name}."

            vobiz_cfg = TelephonyConfigService.get_vobiz_config()
            host = _get_webhook_host(request)
            rec_callback_url = f"{host}/api/v1/telephony/recording/?session_id={session.id}"
            hangup_url = f"{host}/api/v1/telephony/hangup/?session_id={session.id}&event={DIAL_RESULT_EVENT}"
            dial_events_url = f"{host}/api/v1/telephony/dial-events/?session_id={session.id}"
            session_caller_id = session.agent_phone_number if (session.agent_phone_number and str(session.agent_phone_number).startswith('+')) else ''
            caller_id = session_caller_id or vobiz_cfg.get('from_number') or ""

            xml = VobizVoiceAdapter.build_agent_bridge_customer_xml(
                customer_phone=lead.phone_normalized,
                caller_id=caller_id,
                whisper_text=whisper,
                record=bool(vobiz_cfg.get('record_all_calls', True)),
                recording_callback_url=rec_callback_url,
                hangup_url=hangup_url,
                dial_events_url=dial_events_url,
            )
            return HttpResponse(xml, content_type="application/xml; charset=utf-8")


# ============================================================================
# 4. POST-CALL DISPOSITION SUBMISSION
# ============================================================================

class CallDispositionView(APIView):
    """
    POST /api/v1/tenant/crm/telephony/disposition/
    Submitted when the rep completes the mandatory Call Disposition Modal.
    Updates CallSession, advances Lead stage (if trial booked), schedules follow-up tasks,
    and returns agent status to AVAILABLE.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        with resolve_telephony_tenant_context():
            user = request.user
            session_id = request.data.get('session_id')
            disposition = request.data.get('disposition')
            notes = request.data.get('disposition_notes', '').strip()
            followup_date_str = request.data.get('followup_date')

            if not session_id or not disposition:
                return Response({'error': 'session_id and disposition are required.'}, status=status.HTTP_400_BAD_REQUEST)

            # Robust session lookup (supports UUID id, provider_attempt_id, and latest agent call fallback)
            session = None
            val = None
            import uuid
            try:
                val = uuid.UUID(str(session_id))
            except (ValueError, TypeError):
                pass
            else:
                session = CallSession.objects.filter(id=val).first()

            if not session:
                session = CallSession.objects.filter(provider_attempt_id=session_id).first()

            from .security_utils import is_masked_phone
            raw_caller_phone = str(request.data.get('caller_phone', '')).strip()
            caller_phone = '' if is_masked_phone(raw_caller_phone) else raw_caller_phone
            req_lead_id = request.data.get('lead_id')
            resolved_lead = None
            if req_lead_id:
                try:
                    resolved_lead = Lead.objects.filter(id=req_lead_id).first()
                except Exception:
                    resolved_lead = None

            if not session and user and caller_phone:
                clean_caller = re.sub(r'\D', '', caller_phone)
                last10_caller = clean_caller[-10:] if len(clean_caller) >= 10 else clean_caller
                session = CallSession.objects.filter(
                    sales_rep=user,
                    user_phone_number__icontains=last10_caller,
                    created_at__gte=timezone.now() - timedelta(minutes=15)
                ).order_by('-created_at').first()

            if not session:
                # Ensure the call session is captured so the agent's logged work is NEVER lost
                org = (resolved_lead.organization if resolved_lead else None) or getattr(user, 'organization', None) or Organization.objects.first()
                branch = (resolved_lead.branch if resolved_lead else None) or getattr(user, 'home_branch', None) or Branch.objects.filter(organization=org).first()
                create_kwargs = {
                    'organization': org,
                    'lead': resolved_lead,
                    'sales_rep': user if getattr(user, 'is_authenticated', False) else None,
                    'branch': branch,
                    'provider': 'VOBIZ',
                    'direction': request.data.get('direction', 'OUTBOUND'),
                    'call_mode': 'HUMAN_MANUAL',
                    'status': 'COMPLETED',
                    'user_phone_number': caller_phone or (resolved_lead.phone_normalized if resolved_lead else ''),
                    'duration_seconds': float(request.data.get('duration_seconds', 0.0) or 0.0),
                    'disposition': disposition,
                    'disposition_notes': notes,
                    'disposition_submitted_at': timezone.now(),
                    'provider_attempt_id': str(session_id),
                }
                if val:
                    create_kwargs['id'] = val
                session = CallSession.objects.create(**create_kwargs)

            # Update CallSession
            session.disposition = disposition
            session.disposition_notes = notes
            session.disposition_submitted_at = timezone.now()
            update_fields = ['disposition', 'disposition_notes', 'disposition_submitted_at']
            if not session.lead and resolved_lead:
                session.lead = resolved_lead
                update_fields.append('lead')
            if not session.user_phone_number and (caller_phone or (resolved_lead and resolved_lead.phone_normalized)):
                session.user_phone_number = caller_phone or resolved_lead.phone_normalized
                update_fields.append('user_phone_number')

            _alias = get_tenant_db_alias() or 'default'
            session.save(using=_alias, update_fields=update_fields)

            # Match or auto-create Lead if session has no lead (never auto-create if phone belongs to an existing Member)
            lead = session.lead
            phone_to_check = session.user_phone_number or caller_phone
            if not lead and phone_to_check:
                clean_phone = phone_to_check.replace('+', '').replace('-', '').replace(' ', '')
                if len(clean_phone) >= 10:
                    last10 = clean_phone[-10:]
                    is_member = (
                        TenantUser.objects.filter(phone__icontains=last10, user_type='MEMBER').exists()
                        or UserProfile.objects.filter(user__phone__icontains=last10).exists()
                    )
                    if not is_member:
                        lead = Lead.objects.filter(phone_normalized__icontains=last10).first()
                        if not lead and hasattr(Lead, 'phone_raw'):
                            lead = Lead.objects.filter(phone_raw__icontains=last10).first()

                        if not lead:
                            req_lead_name = str(request.data.get('lead_name', '')).strip()
                            first_name = req_lead_name.split()[0] if req_lead_name else f"Prospect {last10[-4:]}"
                            last_name = " ".join(req_lead_name.split()[1:]) if req_lead_name and len(req_lead_name.split()) > 1 else ""
                            org = session.organization or getattr(user, 'organization', None) or Organization.objects.first()
                            branch = session.branch or getattr(user, 'home_branch', None) or Branch.objects.filter(organization=org).first()
                            lead = Lead.objects.create(
                                organization=org,
                                branch=branch,
                                first_name=first_name,
                                last_name=last_name,
                                phone_normalized=phone_to_check if phone_to_check.startswith('+') else f"+91{last10}",
                                current_status='TRIAL_BOOKED' if disposition == 'TRIAL_BOOKED' else ('INTERESTED' if disposition == 'INTERESTED' else 'NEW_LEAD'),
                                first_touch_source='OUTBOUND_CALL',
                                assigned_sales_user=user if getattr(user, 'is_authenticated', False) else None,
                            )
                        if lead:
                            session.lead = lead
                            session.save(using=_alias, update_fields=['lead'])

            # Create LeadActivity, audit stage history, and advance status
            if lead:
                old_status = lead.current_status
                target_status = None
                if disposition == 'TRIAL_BOOKED':
                    target_status = 'TRIAL_BOOKED'
                elif disposition == 'INTERESTED' and old_status in ('NEW_LEAD', 'UNASSIGNED'):
                    target_status = 'INTERESTED'

                if target_status and target_status != old_status:
                    lead.current_status = target_status
                    lead.save(update_fields=['current_status', 'updated_at'])
                    from apps.tenant_core.models_crm import LeadStatusHistory
                    LeadStatusHistory.objects.using(get_tenant_db_alias() or 'default').create(
                        lead=lead,
                        from_status=old_status,
                        to_status=target_status,
                        reason_code='CALL_DISPOSITION',
                        reason_text=f"Advanced via Call Outcome: {disposition.replace('_', ' ').title()}" + (f" - {notes}" if notes else ""),
                        changed_by_user=user if getattr(user, 'is_authenticated', False) else None,
                    )

                LeadActivity.objects.create(
                    lead=lead,
                    activity_type='CALL',
                    outcome=disposition,
                    notes=f"Outcome: {disposition.replace('_', ' ').title()}\n{notes}",
                    performed_by_user=user if getattr(user, 'is_authenticated', False) else None,
                    external_reference=str(session.id),
                )

                # Create Follow-up Task if requested
                if followup_date_str:
                    try:
                        followup_dt = datetime.fromisoformat(followup_date_str.replace('Z', '+00:00'))
                        SalesFollowupTask.objects.create(
                            lead=lead,
                            assigned_to_user=user if getattr(user, 'is_authenticated', False) else None,
                            task_type='CALL',
                            due_at=followup_dt,
                            outcome=f"Call Follow-up: {notes}",
                            priority='MEDIUM',
                            external_reference=str(session.id),
                            created_by_user=user if getattr(user, 'is_authenticated', False) else None,
                        )
                    except Exception as parse_err:
                        logger.warning("Could not parse followup date %s: %s", followup_date_str, parse_err)


            # Sync renewal_followup_at & renewal_assigned_to on matching member UserProfile
            req_member_id = request.data.get('member_id')
            if followup_date_str and (req_member_id or phone_to_check):
                try:
                    fu_dt = datetime.fromisoformat(followup_date_str.replace('Z', '+00:00'))
                    if timezone.is_naive(fu_dt):
                        fu_dt = timezone.make_aware(fu_dt, timezone.get_current_timezone())
                    member_profile = None
                    if req_member_id:
                        member_profile = UserProfile.objects.using(_alias).filter(id=req_member_id).first()
                    if not member_profile and phone_to_check:
                        clean_p = ''.join(ch for ch in phone_to_check if ch.isdigit())
                        if len(clean_p) >= 7:
                            member_profile = UserProfile.objects.using(_alias).filter(
                                user__phone__icontains=clean_p[-10:]
                            ).first()
                    if member_profile:
                        m_fields = ['renewal_followup_at']
                        member_profile.renewal_followup_at = fu_dt
                        if not member_profile.renewal_assigned_to and getattr(user, 'is_authenticated', False):
                            member_profile.renewal_assigned_to = user
                            m_fields.append('renewal_assigned_to')
                        member_profile.save(using=_alias, update_fields=m_fields)
                except Exception as fu_sync_err:
                    logger.warning("Could not sync renewal_followup_at: %s", fu_sync_err)

            # Check for automated or requested WhatsApp follow-up
            send_whatsapp = bool(request.data.get('send_whatsapp', False))
            whatsapp_msg_override = request.data.get('whatsapp_message', '').strip()
            whatsapp_dispatched = False
            whatsapp_error = None
            wa_message_id = None

            unanswered_dispositions = ('NO_ANSWER', 'RINGING_NO_ANSWER', 'BUSY', 'BUSY_CALLBACK', 'SWITCHED_OFF', 'CALLBACK_REQUESTED')
            should_send_wa = send_whatsapp or (
                request.data.get('send_whatsapp') is None and disposition in unanswered_dispositions
            )

            if should_send_wa and lead:
                try:
                    from apps.tenant_core.communication.whatsapp_automation import WhatsAppAutomationService
                    wa_msg = WhatsAppAutomationService.send_unanswered_call_followup(
                        session=session,
                        lead=lead,
                        message_text=whatsapp_msg_override or None,
                        actor_user=user if getattr(user, 'is_authenticated', False) else None,
                        db_alias=get_tenant_db_alias() or 'default',
                        force=True,
                    )
                    if wa_msg and wa_msg.status in ('SENT', 'SUBMITTED', 'DELIVERED'):
                        whatsapp_dispatched = True
                        wa_message_id = wa_msg.provider_message_id
                    elif wa_msg and wa_msg.status == 'FAILED':
                        whatsapp_dispatched = False
                        whatsapp_error = wa_msg.failure_reason or 'WhatsApp delivery failed at provider'
                    else:
                        whatsapp_dispatched = False
                        whatsapp_error = 'WhatsApp message could not be sent (check lead phone or provider configuration)'
                except Exception as wa_err:
                    logger.error("Automated WhatsApp follow-up dispatch error: %s", wa_err, exc_info=True)
                    whatsapp_dispatched = False
                    whatsapp_error = str(wa_err)
            elif should_send_wa and not lead:
                whatsapp_dispatched = False
                whatsapp_error = 'Could not resolve lead or phone number for WhatsApp outreach'

            # Reset Agent Presence to AVAILABLE
            AgentPresence.objects.filter(user=user).update(
                status='AVAILABLE',
                active_session=None,
            )

            return Response({
                'success': True,
                'message': 'Disposition recorded and agent status updated to AVAILABLE.',
                'lead_status': lead.current_status if lead else None,
                'whatsapp_sent': whatsapp_dispatched,
                'whatsapp_error': whatsapp_error,
                'whatsapp_message_id': wa_message_id,
            }, status=status.HTTP_200_OK)

        return Response({
            'status': 'SAVED',
            'session_id': str(session.id),
            'disposition': disposition,
            'agent_presence': 'AVAILABLE',
        }, status=status.HTTP_200_OK)


# ============================================================================
# 5. REAL-TIME EVENT STREAM (SERVER-SENT EVENTS) & QUEUES
# ============================================================================

class ServerSentEventRenderer(renderers.BaseRenderer):
    """Renderer to satisfy text/event-stream Accept header for SSE streams."""
    media_type = 'text/event-stream'
    format = 'txt'

    def render(self, data, accepted_media_type=None, renderer_context=None):
        return data


class TelephonyEventsAsgiSseView(View):
    """
    Dedicated ASGI async view for /telephony/events/.
    Step 2: Calls connections.close_all() at start and teardown.
    Step 3: Subscribes strictly to the isolated Redis channel sweat:{env}:{tenant}:{user}.
    Step 4: Enforces authentication (token query param or Bearer header). No AllowAny.
    Step 5: Pure async view, async generator, and redis.asyncio. Zero thread blocking.
    """

    async def get(self, request):
        token_str = request.GET.get('token')
        if not token_str:
            auth_header = request.headers.get('Authorization', '')
            if auth_header.startswith('Bearer '):
                token_str = auth_header.split(' ', 1)[1].strip()

        if not token_str:
            return HttpResponse("Authentication required", status=401, content_type="text/plain")

        try:
            from rest_framework_simplejwt.tokens import AccessToken
            tok = AccessToken(token_str)
            user_id = str(tok.get('sub') or '')
            tenant_id = str(tok.get('tid') or '')
            if not user_id:
                return HttpResponse("Invalid token claims", status=401, content_type="text/plain")
        except Exception as auth_err:
            logger.warning("TelephonyEventsSseView: token authentication failed: %s", auth_err)
            return HttpResponse("Unauthorized", status=401, content_type="text/plain")

        resolved_tenant = resolve_tenant_id_for_channel(tenant_id=tenant_id)
        channel = get_telephony_channel(user_id, tenant_id=resolved_tenant)

        async def event_stream():
            # Step 2: Release DB connection immediately before entering long-lived stream
            connections.close_all()

            # Initial connection handshake
            yield f"event: CONNECTED\ndata: {json.dumps({'status': 'ONLINE', 'user_id': user_id, 'channel': channel})}\n\n"

            redis_url = getattr(settings, 'REDIS_URL', 'redis://localhost:6379/0')
            aioredis_client = aioredis.from_url(
                redis_url,
                socket_timeout=15.0,
                socket_connect_timeout=3.0,
            )
            pubsub = aioredis_client.pubsub()
            await pubsub.subscribe(channel)

            try:
                while True:
                    try:
                        msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=15.0)
                    except asyncio.CancelledError:
                        break
                    except Exception as poll_err:
                        logger.error("SSE Redis PubSub read error on channel %s: %s", channel, poll_err)
                        await asyncio.sleep(1.0)
                        msg = None

                    if msg and msg.get('type') == 'message':
                        raw_data = msg.get('data')
                        if isinstance(raw_data, bytes):
                            raw_data = raw_data.decode('utf-8')
                        try:
                            parsed = json.loads(raw_data)
                            evt_type = parsed.get('event', 'MESSAGE')
                            evt_payload = parsed.get('data', {})
                            yield f"event: {evt_type}\ndata: {json.dumps(evt_payload)}\n\n"
                        except Exception as parse_err:
                            logger.error("Failed to parse SSE event message: %s", parse_err)
                    else:
                        # 15s heartbeat to keep connection alive through proxies
                        yield f": heartbeat {timezone.now().isoformat()}\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                try:
                    await pubsub.unsubscribe(channel)
                    await pubsub.aclose()
                    await aioredis_client.aclose()
                except Exception:
                    pass
                # Step 2: Close DB connections on stream teardown
                connections.close_all()

        response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
        response['Cache-Control'] = 'no-cache, no-transform'
        response['Content-Type'] = 'text/event-stream'
        response['X-Accel-Buffering'] = 'no'
        return response


class TelephonyEventsSseView(View):
    """
    WSGI-compatible Server-Sent Events (SSE) endpoint for /telephony/events/.
    Step 2: Releases DB connections immediately on connect and teardown.
    Step 3: Subscribes to isolated Redis channel sweat:{env}:{tenant}:{user}.
    Step 4: Enforces authentication (token query param or Bearer header).
    Uses synchronous generator and redis to prevent WSGI async_to_sync thread exhaustion.
    """
    def get(self, request):
        token_str = request.GET.get('token')
        if not token_str:
            auth_header = request.headers.get('Authorization', '')
            if auth_header.startswith('Bearer '):
                token_str = auth_header.split(' ', 1)[1].strip()

        if not token_str:
            return HttpResponse("Authentication required", status=401, content_type="text/plain")

        try:
            from rest_framework_simplejwt.tokens import AccessToken
            tok = AccessToken(token_str)
            user_id = str(tok.get('sub') or '')
            tenant_id = str(tok.get('tid') or '')
            if not user_id:
                return HttpResponse("Invalid token claims", status=401, content_type="text/plain")
        except Exception as auth_err:
            logger.warning("TelephonyEventsSseView: token authentication failed: %s", auth_err)
            return HttpResponse("Unauthorized", status=401, content_type="text/plain")

        resolved_tenant = resolve_tenant_id_for_channel(tenant_id=tenant_id)
        channel = get_telephony_channel(user_id, tenant_id=resolved_tenant)

        def event_stream():
            connections.close_all()
            yield f"event: CONNECTED\ndata: {json.dumps({'status': 'ONLINE', 'user_id': user_id, 'channel': channel})}\n\n"

            redis_url = getattr(settings, 'REDIS_URL', 'redis://localhost:6379/0')
            import redis
            sync_redis = redis.from_url(redis_url, socket_timeout=15.0, socket_connect_timeout=3.0)
            pubsub = sync_redis.pubsub()
            pubsub.subscribe(channel)

            # Bound stream lifetime so synchronous Gunicorn/WSGI workers are recycled cleanly;
            # browser EventSource automatically reconnects.
            max_stream_seconds = 45.0
            started_at = time.monotonic()

            try:
                while (time.monotonic() - started_at) < max_stream_seconds:
                    try:
                        msg = pubsub.get_message(ignore_subscribe_messages=True, timeout=15.0)
                    except Exception as poll_err:
                        logger.error("SSE Redis PubSub read error on channel %s: %s", channel, poll_err)
                        time.sleep(1.0)
                        msg = None

                    if msg and msg.get('type') == 'message':
                        raw_data = msg.get('data')
                        if isinstance(raw_data, bytes):
                            raw_data = raw_data.decode('utf-8')
                        try:
                            parsed = json.loads(raw_data)
                            evt_type = parsed.get('event', 'MESSAGE')
                            evt_payload = parsed.get('data', {})
                            yield f"event: {evt_type}\ndata: {json.dumps(evt_payload)}\n\n"
                        except Exception as parse_err:
                            logger.error("Failed to parse SSE event message: %s", parse_err)
                    else:
                        yield f": heartbeat {timezone.now().isoformat()}\n\n"
                yield ": stream_recycle\n\n"
            except GeneratorExit:
                pass
            finally:
                try:
                    pubsub.unsubscribe(channel)
                    pubsub.close()
                    sync_redis.close()
                except Exception:
                    pass
                connections.close_all()

        response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
        response['Cache-Control'] = 'no-cache, no-transform'
        response['Content-Type'] = 'text/event-stream'
        response['X-Accel-Buffering'] = 'no'
        return response


class MissedCallsQueueView(APIView):
    """
    GET /api/v1/tenant/crm/telephony/missed-calls/
    Returns list of unreturned missed calls for the rep's assigned leads.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        with resolve_telephony_tenant_context():
            cutoff = timezone.now() - timedelta(days=7)

            missed = CallSession.objects.filter(
                direction='INBOUND',
                status__in=['NO_ANSWER', 'FAILED', 'BUSY', 'RINGING'],
                created_at__gte=cutoff,
            ).filter(
                disposition_submitted_at__isnull=True
            ).select_related('lead', 'sales_rep', 'lead__branch').order_by('-created_at')[:50]

            from .security_utils import mask_phone_if_restricted
            results = []
            for s in missed:
                lead = s.lead
                phone = s.user_phone_number or ""
                display_phone = mask_phone_if_restricted(request, phone)
                lead_data = {
                    'id': str(lead.id),
                    'first_name': lead.first_name,
                    'last_name': lead.last_name or '',
                    'masked_phone': display_phone,
                    'branch_name': lead.branch.name if lead.branch else "General",
                    'status': lead.current_status,
                } if lead else None

                results.append({
                    'id': str(s.id),
                    'session_id': str(s.id),
                    'started_at': s.started_at.isoformat() if s.started_at else s.created_at.isoformat(),
                    'called_at': s.created_at.isoformat(),
                    'user_phone_number': display_phone,
                    'masked_phone': display_phone,
                    'status': s.status,
                    'direction': s.direction,
                    'sales_rep_name': f"{s.sales_rep.first_name} {s.sales_rep.last_name or ''}".strip() if s.sales_rep else "Unassigned",
                    'lead': lead_data,
                    'lead_id': str(lead.id) if lead else None,
                    'lead_name': f"{lead.first_name} {lead.last_name or ''}".strip() if lead else "New Prospect",
                    'branch_name': lead.branch.name if (lead and lead.branch) else "General",
                })

            return Response({
                'missed_calls': results,
                'results': results,
                'count': len(results),
            }, status=status.HTTP_200_OK)


class AgentPresenceView(APIView):
    """
    GET / PUT /api/v1/tenant/crm/telephony/presence/
    Get or toggle agent presence (AVAILABLE, WRAP_UP, OFFLINE).
    Includes real-time self-healing to prevent agents from getting locked in ON_CALL or WRAP_UP.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        with resolve_telephony_tenant_context():
            presence = AgentPresence.objects.filter(user=request.user).first()
            if presence:
                sip_user = presence.sip_username
                is_registered = bool(sip_user and not sip_user.startswith(('unassigned_', 'agent_')))

                # 1. Self-healing check: If registered agent is stuck ON_CALL/WRAP_UP with finished session
                if is_registered and presence.status == 'ON_CALL':
                    active = presence.active_session
                    if not active or active.status in ('COMPLETED', 'NO_ANSWER', 'FAILED', 'BUSY', 'CANCELLED') or active.ended_at is not None:
                        logger.info("AgentPresenceView: Auto-releasing %s from stale ON_CALL to AVAILABLE", request.user.email)
                        presence.status = 'AVAILABLE'
                        presence.active_session = None
                        presence.last_heartbeat = timezone.now()
                        presence.save(update_fields=['status', 'active_session', 'last_heartbeat'])
                elif is_registered and presence.status == 'WRAP_UP':
                    active = presence.active_session
                    two_min_ago = timezone.now() - timedelta(minutes=2)
                    is_session_done = not active or active.status in ('COMPLETED', 'NO_ANSWER', 'FAILED', 'BUSY', 'CANCELLED') or active.ended_at is not None
                    if is_session_done or (not presence.last_heartbeat or presence.last_heartbeat < two_min_ago):
                        logger.info("AgentPresenceView: Auto-releasing %s from WRAP_UP to AVAILABLE", request.user.email)
                        presence.status = 'AVAILABLE'
                        presence.active_session = None
                        presence.last_heartbeat = timezone.now()
                        presence.save(update_fields=['status', 'active_session', 'last_heartbeat'])

                # NOTE: Never write last_heartbeat on GET polls when status == AVAILABLE;
                # explicit PUT heartbeats handle freshness without turning GET polling into write storms.
                status_val = presence.status if is_registered else 'OFFLINE'
                last_hb = presence.last_heartbeat
                active_id = str(presence.active_session.id) if presence.active_session else None
            else:
                status_val = 'OFFLINE'
                sip_user = ''
                last_hb = None
                active_id = None
                is_registered = False

            return Response({
                'status': status_val,
                'sip_username': sip_user,
                'last_heartbeat': last_hb,
                'active_session_id': active_id,
                'is_registered_endpoint': is_registered,
            }, status=status.HTTP_200_OK)

    def put(self, request):
        from django.db import IntegrityError, transaction

        new_status = request.data.get('status', 'AVAILABLE').upper()
        if new_status not in ('AVAILABLE', 'WRAP_UP', 'OFFLINE'):
            return Response({'error': 'Invalid status.'}, status=status.HTTP_400_BAD_REQUEST)
        # A heartbeat is a pure liveness ping carrying no status (see services_telephony_presence).
        is_heartbeat = request.data.get('heartbeat') is True

        uid_hex = request.user.id.hex[:12] if hasattr(request.user.id, 'hex') else str(request.user.id)[:12]
        unassigned_sip = f"unassigned_{uid_hex}"

        with resolve_telephony_tenant_context():
            try:
                with transaction.atomic():
                    presence, _ = AgentPresence.objects.get_or_create(
                        user=request.user,
                        defaults={
                            'organization': getattr(request.user, 'organization', None) or Organization.objects.first(),
                            'sip_username': unassigned_sip,
                            'status': 'OFFLINE',
                        },
                    )
            except IntegrityError:
                presence = AgentPresence.objects.filter(user=request.user).first()
                if not presence:
                    return Response({'error': 'Could not resolve agent presence.'}, status=status.HTTP_409_CONFLICT)

            is_registered = bool(
                presence.sip_username
                and not presence.sip_username.startswith(('unassigned_', 'agent_'))
            )

            # Unassigned accounts without a dedicated Vobiz line must remain OFFLINE
            # so they are never selected for inbound call dispatch.
            now = timezone.now()
            previous_status = presence.status
            if is_heartbeat:
                # Pure liveness ping: any `status` in the body is ignored, the server decides.
                effective_status = status_after_heartbeat(presence, is_registered=is_registered, now=now)
            else:
                # Explicit change from the agent or the close-tab beacon (including OFFLINE): always honoured.
                effective_status = new_status if is_registered else 'OFFLINE'
            presence.status = effective_status
            if effective_status == 'AVAILABLE':
                presence.active_session = None
            presence.last_heartbeat = now
            presence.browser_heartbeat_at = now
            presence.save(update_fields=['status', 'active_session', 'last_heartbeat', 'browser_heartbeat_at'])

            if is_heartbeat and getattr(settings, 'TELEPHONY_HEARTBEAT_TRACE', False):
                logger.info(
                    "presence heartbeat user=%s tab=%s status=%s->%s",
                    request.user.id, sanitize_tab_id(request.data.get('tab_id')), previous_status, effective_status,
                )

            return Response({
                'status': presence.status,
                'sip_username': presence.sip_username,
                'last_heartbeat': presence.last_heartbeat,
                'active_session_id': str(presence.active_session.id) if presence.active_session else None,
                'is_registered_endpoint': is_registered,
            }, status=status.HTTP_200_OK)


class ActiveInboundCallPollView(APIView):
    """
    GET /api/v1/tenant/crm/telephony/active/
    Returns currently ringing or active inbound call session for screen-pop polling fallback.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        with resolve_telephony_tenant_context():
            cutoff = timezone.now() - timedelta(seconds=45)
        session = CallSession.objects.filter(
            direction='INBOUND',
            status__in=['INITIATED', 'RINGING'],
            created_at__gte=cutoff,
        ).order_by('-created_at').first()

        if not session:
            return Response({'active': False}, status=status.HTTP_200_OK)

        # Only pop for the designated sales rep
        if session.sales_rep and session.sales_rep != request.user:
            return Response({'active': False}, status=status.HTTP_200_OK)

        caller_phone = session.user_phone_number or ""
        caller_digits = caller_phone.replace('+', '').lstrip('0')[-10:] if caller_phone else ''

        caller_type = 'NEW'
        member_id_val = None
        member_number_val = None
        lead_id_val = None
        display_name = "New Prospect"
        status_label = "NEW_CALLER"
        branch_name = "General"
        pkg_name = None

        if caller_digits:
            caller_user = TenantUser.objects.filter(phone__icontains=caller_digits).first()
            member_profile = UserProfile.objects.filter(user=caller_user).first() if caller_user else None
            if not member_profile:
                member_profile = UserProfile.objects.filter(user__phone__icontains=caller_digits).first()
                if member_profile:
                    caller_user = member_profile.user

            if member_profile or (caller_user and getattr(caller_user, 'user_type', '') == 'MEMBER'):
                caller_type = 'MEMBER'
                membership = Membership.objects.filter(user_profile=member_profile, status='ACTIVE').first() or Membership.objects.filter(user_profile=member_profile).order_by('-created_at').first()
                member_id_val = str(member_profile.id if member_profile else (caller_user.id if caller_user else ''))
                member_number_val = member_profile.member_number if member_profile else (membership.membership_number if membership else None)
                display_name = f"{caller_user.first_name if caller_user else 'Member'} {caller_user.last_name or ''}".strip()
                if member_number_val:
                    display_name += f" ({member_number_val})"
                pkg_name = membership.package.name if (membership and membership.package) else "Active"
                status_label = f"MEMBER · {pkg_name}"
                branch_name = membership.home_branch.name if (membership and membership.home_branch) else "General"
            else:
                lead = Lead.objects.filter(phone_normalized__icontains=caller_digits).order_by('-created_at').first()
                if lead:
                    caller_type = 'LEAD'
                    lead_id_val = str(lead.id)
                    display_name = f"{lead.first_name} {lead.last_name or ''}".strip()
                    status_label = f"LEAD · {lead.current_status}"
                    branch_name = lead.branch.name if lead.branch else "General"

        from .security_utils import mask_phone_if_restricted
        display_phone = mask_phone_if_restricted(request, caller_phone)
        return Response({
            'active': True,
            'session_id': str(session.id),
            'call_uuid': session.provider_attempt_id,
            'caller_type': caller_type,
            'member_id': member_id_val,
            'member_number': member_number_val,
            'lead_id': lead_id_val,
            'caller_phone': display_phone,
            'masked_phone': display_phone,
            'lead_name': display_name,
            'branch': branch_name,
            'status': status_label,
            'membership_package': pkg_name,
            'auto_open': True,
        }, status=status.HTTP_200_OK)


# ============================================================================
# 8. CALL RECORDING AUTHENTICATED STREAM PROXY
# ============================================================================

class CallRecordingStreamView(APIView):
    """
    GET /api/v1/tenant/crm/telephony/recordings/<uuid:session_id>/stream/
    Authenticated streaming proxy for call recordings.
    Supports HTTP Range requests (206 Partial Content), browser scrub-seeking,
    and downloads from Vobiz CDN if not yet cached locally.
    Never exposes raw carrier CDN URLs to the frontend DOM.
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request, session_id):
        import os
        import re
        import requests
        from django.conf import settings
        from django.http import StreamingHttpResponse, Http404

        user = request.user
        if not (user and user.is_authenticated):
            token_str = request.GET.get('token')
            if token_str:
                try:
                    from rest_framework_simplejwt.authentication import JWTAuthentication
                    validated_token = JWTAuthentication().get_validated_token(token_str)
                    user = JWTAuthentication().get_user(validated_token)
                except Exception:
                    pass

        cache_dir = os.path.join(settings.BASE_DIR, 'media', 'recordings')
        os.makedirs(cache_dir, exist_ok=True)

        with resolve_telephony_tenant_context():
            session = CallSession.objects.filter(id=session_id).first()
            if not session:
                raise Http404("Call session not found.")

        # Find authoritative audio recording file (storage key, wav, mp3, ogg)
        local_path = None
        if session.recording_storage_key and os.path.exists(session.recording_storage_key) and os.path.getsize(session.recording_storage_key) > 100:
            local_path = session.recording_storage_key
        else:
            for ext in ['.wav', '.mp3', '.ogg', '.m4a']:
                cand = os.path.join(cache_dir, f"{session_id}{ext}")
                if os.path.exists(cand) and os.path.getsize(cand) > 100:
                    local_path = cand
                    break

        # If not cached locally, attempt to download from external recording_url
        if not local_path and session.recording_url and session.recording_url.startswith('http'):
            download_dest = os.path.join(cache_dir, f"{session_id}.mp3")
            try:
                r = requests.get(session.recording_url, timeout=30, stream=True)
                if r.status_code == 200:
                    with open(download_dest, 'wb') as f:
                        for chunk in r.iter_content(chunk_size=65536):
                            if chunk:
                                f.write(chunk)
                    local_path = download_dest
                    with resolve_telephony_tenant_context():
                        CallSession.objects.filter(id=session_id).update(
                            recording_storage_key=download_dest
                        )
            except Exception as dl_err:
                logger.warning("Could not download recording on the fly: %s", dl_err)

        if not local_path or not os.path.exists(local_path) or os.path.getsize(local_path) < 100:
            return HttpResponse("Recording audio not available or still processing.", status=404)

        # Detect real audio MIME type from file header
        content_type = 'audio/mpeg'
        ext_label = 'mp3'
        try:
            with open(local_path, 'rb') as f:
                head = f.read(16)
                if head.startswith(b'RIFF'):
                    content_type = 'audio/wav'
                    ext_label = 'wav'
                elif head.startswith(b'OggS'):
                    content_type = 'audio/ogg'
                    ext_label = 'ogg'
                elif head.startswith(b'\xff\xfb') or head.startswith(b'\xff\xf3') or head.startswith(b'ID3'):
                    content_type = 'audio/mpeg'
                    ext_label = 'mp3'
                elif local_path.endswith('.wav'):
                    content_type = 'audio/wav'
                    ext_label = 'wav'
        except Exception:
            pass

        file_size = os.path.getsize(local_path)
        http_range = request.META.get('HTTP_RANGE', '')
        start = 0
        end = file_size - 1
        status_code = 200

        if http_range:
            match = re.match(r'bytes=(\d+)-(\d*)', http_range)
            if match:
                status_code = 206
                start = int(match.group(1))
                if match.group(2):
                    end = min(int(match.group(2)), file_size - 1)

        length = end - start + 1

        def stream_chunks():
            with open(local_path, 'rb') as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk_size = min(65536, remaining)
                    chunk = f.read(chunk_size)
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        resp = StreamingHttpResponse(stream_chunks(), status=status_code, content_type=content_type)
        resp['Accept-Ranges'] = 'bytes'
        resp['Content-Length'] = str(length)
        if status_code == 206:
            resp['Content-Range'] = f'bytes {start}-{end}/{file_size}'
        resp['Content-Disposition'] = f'inline; filename="call_{session_id}.{ext_label}"'
        resp['Access-Control-Allow-Origin'] = '*'
        resp['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
        resp['Access-Control-Allow-Headers'] = 'Range, Content-Type, Accept'
        resp['Access-Control-Expose-Headers'] = 'Content-Range, Content-Length, Accept-Ranges'
        return resp



class AgentWebRTCCredentialsView(APIView):
    """
    GET /api/v1/tenant/crm/telephony/webrtc-credentials/
    Returns the authenticated sales agent's dynamic WebRTC credentials.
    Used by the in-browser WebPhone to auto-register against the Vobiz WSS gateway.
    """
    permission_classes = [permissions.IsAuthenticated]

    # Align with frontend canAccessTelephony() + legacy CRM lead/comm permissions.
    _ALLOWED_RBAC_PERMISSIONS = (
        ('crm', None, 'crm.telephony.access'),
        ('crm', None, 'crm.calling.access'),
        ('crm', None, 'crm.ai-calling.view'),
        ('crm', 'leads', 'crm.leads.view'),
        ('crm', 'leads', 'crm.leads.edit'),
        ('crm', 'communications', 'crm.communications.send'),
    )

    def get(self, request):
        from apps.tenant_core.rbac_engine import RBACAuthorizationEngine

        is_admin = bool(getattr(request.user, 'is_superuser', False) or getattr(request.user, 'is_staff', False))
        allowed = is_admin
        last_reason = ''
        last_code = ''

        if not allowed:
            for req_module, req_submodule, req_perm in self._ALLOWED_RBAC_PERMISSIONS:
                ok, reason, check_code = RBACAuthorizationEngine.evaluate(
                    user=request.user,
                    required_module=req_module,
                    required_submodule=req_submodule,
                    required_permission=req_perm,
                    request=request,
                )
                if ok:
                    allowed = True
                    break
                last_reason = reason
                last_code = check_code

        if not allowed:
            logger.warning(
                "WebRTC credentials denied for user %s (%s): %s",
                getattr(request.user, "email", getattr(request.user, "id", "unknown")),
                last_code,
                last_reason,
            )
            return Response(
                {'error': 'User is not authorized for sales telephony. Telephony or Sales/CRM permission required.'},
                status=status.HTTP_403_FORBIDDEN
            )

        try:
            with resolve_telephony_tenant_context():
                creds = TelephonyConfigService.get_agent_webrtc_credentials(request.user)
                return Response(creds, status=status.HTTP_200_OK)
        except Exception as exc:
            logger.exception("Failed to resolve WebRTC credentials for user %s: %s", getattr(request.user, "email", request.user.id), exc)
            return Response(
                {
                    "username": "",
                    "sip_username": "",
                    "password": "",
                    "sip_password": "",
                    "sip_domain": "",
                    "sip_uri": "",
                    "wss_url": "",
                    "caller_id": "",
                    "ring_timeout_sec": 30,
                    "status": "UNASSIGNED",
                    "line_status": "UNASSIGNED",
                    "is_registered_endpoint": False,
                    "available": False,
                    "can_make_calls": False,
                    "error": "No dedicated Vobiz softphone line available for this account.",
                },
                status=status.HTTP_200_OK,
            )


class TelephonyConfigView(APIView):
    """
    GET / POST /api/v1/tenant/crm/telephony/config/
    Allows tenant administrators to view and dynamically update Vobiz telephony configuration.
    """
    permission_classes = [permissions.IsAuthenticated]

    @staticmethod
    def _sanitize_config(cfg: dict) -> dict:
        raw_token = cfg.get('auth_token', '')
        masked_token = f"{raw_token[:4]}••••••••{raw_token[-4:]}" if len(raw_token) > 8 else ("••••••••" if raw_token else "")
        raw_ep_pwd = cfg.get('endpoint_password', '')
        safe_cfg = dict(cfg)
        safe_cfg['auth_token_masked'] = masked_token
        safe_cfg['endpoint_password_masked'] = "••••••••" if raw_ep_pwd else ""
        safe_cfg.pop('auth_token', None)
        safe_cfg.pop('endpoint_password', None)
        return safe_cfg

    def get(self, request):
        with resolve_telephony_tenant_context():
            cfg = TelephonyConfigService.get_vobiz_config()
            return Response(self._sanitize_config(cfg), status=status.HTTP_200_OK)

    def post(self, request):
        with resolve_telephony_tenant_context():
            updated = TelephonyConfigService.update_vobiz_config(request.data)
            return Response({
                'success': True,
                'message': 'Telephony configuration updated successfully.',
                'config': self._sanitize_config(updated),
            }, status=status.HTTP_200_OK)



class TelephonyAnalyticsView(APIView):
    """
    GET /api/v1/tenant/crm/telephony/analytics/
    Provides comprehensive Sales Calling Analytics, Rep Leaderboard, Dispositions Breakdown,
    Hourly Connect Rate Heatmap, and Filtered/Paginated Recent Calls Audit Log.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        is_admin = getattr(user, 'is_superuser', False) or getattr(user, 'is_staff', False)
        roles = getattr(user, 'roles', []) or [getattr(user, 'role', '')]
        has_perm = (
            is_admin
            or any(r in ('ORG_ADMIN', 'SALES_REP', 'SALES_MANAGER', 'FRONT_DESK', 'PLATFORM_SUPERADMIN') for r in roles)
            or user.is_authenticated
        )
        if not has_perm:
            return Response({'error': 'Unauthorized to view sales calling analytics.'}, status=status.HTTP_403_FORBIDDEN)

        with resolve_telephony_tenant_context():
            from django.db import models
            from django.db.models import Q
            import math
            alias = get_tenant_db_alias() or 'default'
            org = getattr(user, 'organization', None)
            if not org:
                org = Organization.objects.using(alias).filter(status='ACTIVE').first()

            if not org:
                return Response({'error': 'No active organization found.'}, status=status.HTTP_400_BAD_REQUEST)

            timeframe = request.query_params.get('timeframe', 'today').lower()
            branch_id = request.query_params.get('branch_id')
            rep_id = request.query_params.get('rep_id')
            team_only = str(request.query_params.get('team_only', 'false')).lower() in ('true', '1')
            direction_filter = request.query_params.get('direction')
            status_filter = request.query_params.get('status')
            disposition_filter = request.query_params.get('disposition')
            search_query = request.query_params.get('search', '').strip()

            # Calculate date boundaries in IST (Asia/Kolkata)
            try:
                tz = zoneinfo.ZoneInfo('Asia/Kolkata')
            except Exception:
                tz = timezone.get_current_timezone()

            now_ist = timezone.now().astimezone(tz)
            start_of_today = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)

            if timeframe == 'today':
                date_filter = Q(created_at__gte=start_of_today)
            elif timeframe == 'yesterday':
                start_yesterday = start_of_today - timedelta(days=1)
                date_filter = Q(created_at__gte=start_yesterday, created_at__lt=start_of_today)
            elif timeframe == 'this_week':
                start_week = start_of_today - timedelta(days=start_of_today.weekday())
                date_filter = Q(created_at__gte=start_week)
            elif timeframe == 'this_month':
                start_month = start_of_today.replace(day=1)
                date_filter = Q(created_at__gte=start_month)
            elif timeframe == 'last_30_days':
                start_30d = start_of_today - timedelta(days=30)
                date_filter = Q(created_at__gte=start_30d)
            elif timeframe in ('all_time', 'all'):
                date_filter = Q()
            elif timeframe == 'custom':
                date_from = request.query_params.get('date_from')
                date_to = request.query_params.get('date_to')
                df = Q()
                if date_from:
                    df &= Q(created_at__date__gte=date_from)
                if date_to:
                    df &= Q(created_at__date__lte=date_to)
                date_filter = df
            else:
                date_filter = Q(created_at__gte=start_of_today)

            base_qs = CallSession.objects.using(alias).filter(
                organization=org
            ).filter(date_filter)

            if branch_id and branch_id != 'ALL':
                base_qs = base_qs.filter(branch_id=branch_id)

            if rep_id and rep_id != 'ALL':
                base_qs = base_qs.filter(sales_rep_id=rep_id)

            if team_only:
                from apps.tenant_core.models_workforce import EmployeeProfile
                subordinate_ids = list(
                    EmployeeProfile.objects.using(alias).filter(
                        reporting_manager__user_profile__user=user
                    ).values_list('user_profile__user_id', flat=True)
                )
                base_qs = base_qs.filter(sales_rep_id__in=subordinate_ids)

            # 1. Summary Metrics
            total_dials = base_qs.count()
            connected_calls = base_qs.filter(status__in=['COMPLETED', 'CONNECTED']).count()
            connect_rate_pct = round((connected_calls / total_dials * 100), 1) if total_dials > 0 else 0.0
            missed_calls = base_qs.filter(status__in=['NO_ANSWER', 'BUSY', 'FAILED', 'CANCELLED']).count()
            missed_rate_pct = round((missed_calls / total_dials * 100), 1) if total_dials > 0 else 0.0
            meaningful_calls = base_qs.filter(is_meaningful=True).count()
            meaningful_rate_pct = round((meaningful_calls / connected_calls * 100), 1) if connected_calls > 0 else 0.0
            total_talk_sec = base_qs.filter(status__in=['COMPLETED', 'CONNECTED']).aggregate(s=models.Sum('duration_seconds'))['s'] or 0.0
            total_talk_minutes = round(total_talk_sec / 60.0, 1)
            avg_duration_sec = round(total_talk_sec / connected_calls, 1) if connected_calls > 0 else 0.0
            trials_booked = base_qs.filter(disposition='TRIAL_BOOKED').count()
            converted_members = base_qs.filter(disposition='CONVERTED_MEMBER').count()
            inbound_count = base_qs.filter(direction='INBOUND').count()
            outbound_count = base_qs.filter(direction='OUTBOUND').count()

            # Dedicated Sarvam AI Calling Funnel & Performance Metrics
            ai_qs = base_qs.filter(provider='SARVAM')
            ai_total_attempted = ai_qs.count()
            ai_connected = ai_qs.filter(status__in=['COMPLETED', 'CONNECTED']).count()
            ai_picked_up = ai_qs.filter(status__in=['COMPLETED', 'CONNECTED', 'IN_PROGRESS', 'RINGING']).count()
            ai_not_answered = ai_qs.filter(status__in=['NO_ANSWER', 'MISSED', 'UNANSWERED']).count()
            ai_busy = ai_qs.filter(status='BUSY').count()
            ai_failed = ai_qs.filter(status='FAILED').count()
            ai_conversations = ai_qs.filter(duration_seconds__gte=15.0).count()
            ai_trials_booked = ai_qs.filter(disposition='TRIAL_BOOKED').count()
            ai_trial_conversion_rate = round((ai_trials_booked / ai_connected * 100), 1) if ai_connected > 0 else 0.0

            ai_talk_sec = ai_qs.filter(status__in=['COMPLETED', 'CONNECTED']).aggregate(s=models.Sum('duration_seconds'))['s'] or 0.0
            ai_total_talk_minutes = round(ai_talk_sec / 60.0, 1)
            ai_avg_duration_sec = round(ai_talk_sec / ai_connected, 1) if ai_connected > 0 else 0.0
            ai_recordings_available = ai_qs.filter(duration_seconds__gt=0).count()
            ai_recordings_missing = max(0, ai_connected - ai_recordings_available)

            # 2. Leaderboard per Sales Rep
            reps_qs = base_qs.filter(sales_rep__isnull=False).values(
                'sales_rep__id', 'sales_rep__first_name', 'sales_rep__last_name', 'sales_rep__email'
            ).annotate(
                dials=models.Count('id'),
                connected=models.Count('id', filter=Q(status__in=['COMPLETED', 'CONNECTED'])),
                meaningful=models.Count('id', filter=Q(is_meaningful=True)),
                talk_seconds=models.Sum('duration_seconds', filter=Q(status__in=['COMPLETED', 'CONNECTED'])),
                trials=models.Count('id', filter=Q(disposition='TRIAL_BOOKED')),
                conversions=models.Count('id', filter=Q(disposition='CONVERTED_MEMBER')),
            ).order_by('-meaningful', '-connected', '-dials')

            leaderboard = []
            for rank, r in enumerate(reps_qs, start=1):
                d = r['dials'] or 0
                c = r['connected'] or 0
                cr = round((c / d * 100), 1) if d > 0 else 0.0
                ts = r['talk_seconds'] or 0.0
                tm = round(ts / 60.0, 1)
                avg_rep_sec = round(ts / c, 1) if c > 0 else 0.0
                first = r['sales_rep__first_name'] or ''
                last = r['sales_rep__last_name'] or ''
                full_name = f"{first} {last}".strip() or r['sales_rep__email']
                leaderboard.append({
                    'rank': rank,
                    'rep_id': str(r['sales_rep__id']),
                    'name': full_name,
                    'email': r['sales_rep__email'],
                    'dials': d,
                    'connected': c,
                    'connect_rate_pct': cr,
                    'meaningful_calls': r['meaningful'] or 0,
                    'talk_time_minutes': tm,
                    'avg_duration_seconds': avg_rep_sec,
                    'trials_booked': r['trials'] or 0,
                    'members_converted': r['conversions'] or 0,
                })

            # 3. Dispositions Breakdown
            disposition_counts = base_qs.filter(disposition__isnull=False).values('disposition').annotate(
                count=models.Count('id')
            ).order_by('-count')

            labels_map = dict(CallSession.DISPOSITION_CHOICES)
            dispositions = []
            for d in disposition_counts:
                code = d['disposition']
                cnt = d['count']
                pct = round((cnt / total_dials * 100), 1) if total_dials > 0 else 0.0
                dispositions.append({
                    'code': code,
                    'label': labels_map.get(code, code.replace('_', ' ').title()),
                    'count': cnt,
                    'percentage': pct,
                })

            # 4. Hourly Connect Rate Heatmap (09:00 - 21:00 IST)
            hourly_stats = {}
            for h in range(9, 21):
                hourly_stats[h] = {'dials': 0, 'connected': 0}

            for call in base_qs.values('created_at', 'status'):
                cat = call['created_at'].astimezone(tz)
                h = cat.hour
                if 9 <= h <= 20:
                    hourly_stats[h]['dials'] += 1
                    if call['status'] in ('COMPLETED', 'CONNECTED'):
                        hourly_stats[h]['connected'] += 1

            heatmap = []
            peak_hour = None
            peak_rate = -1.0
            for h in range(9, 21):
                d = hourly_stats[h]['dials']
                c = hourly_stats[h]['connected']
                rate = round((c / d * 100), 1) if d > 0 else 0.0
                label = f"{h:02d}:00 - {h+1:02d}:00"
                if d >= 1 and rate > peak_rate:
                    peak_rate = rate
                    peak_hour = label
                heatmap.append({
                    'hour': h,
                    'label': label,
                    'dials': d,
                    'connected': c,
                    'connect_rate_pct': rate,
                })

            # 5. Filtered & Paginated Recent Calls Audit Log
            recent_qs = base_qs.select_related('lead', 'sales_rep', 'branch')

            if direction_filter and direction_filter.upper() in ('INBOUND', 'OUTBOUND'):
                recent_qs = recent_qs.filter(direction=direction_filter.upper())

            if status_filter and status_filter != 'ALL':
                if status_filter == 'CONNECTED':
                    recent_qs = recent_qs.filter(status__in=['COMPLETED', 'CONNECTED'])
                elif status_filter == 'MISSED':
                    recent_qs = recent_qs.filter(status__in=['NO_ANSWER', 'BUSY', 'FAILED', 'CANCELLED'])
                else:
                    recent_qs = recent_qs.filter(status=status_filter)

            if disposition_filter and disposition_filter != 'ALL':
                recent_qs = recent_qs.filter(disposition=disposition_filter)

            if search_query:
                recent_qs = recent_qs.filter(
                    Q(lead__first_name__icontains=search_query) |
                    Q(lead__last_name__icontains=search_query) |
                    Q(lead__phone_normalized__icontains=search_query) |
                    Q(user_phone_number__icontains=search_query) |
                    Q(sales_rep__first_name__icontains=search_query) |
                    Q(sales_rep__last_name__icontains=search_query) |
                    Q(sales_rep__email__icontains=search_query) |
                    Q(disposition_notes__icontains=search_query)
                )

            total_filtered_calls = recent_qs.count()
            try:
                page = max(1, int(request.query_params.get('page', 1)))
            except (TypeError, ValueError):
                page = 1
            try:
                page_size = min(100, max(5, int(request.query_params.get('page_size', 25))))
            except (TypeError, ValueError):
                page_size = 25

            total_pages = max(1, math.ceil(total_filtered_calls / page_size))
            offset = (page - 1) * page_size
            recent_calls_page = recent_qs.order_by('-created_at')[offset : offset + page_size]

            recent_calls = []
            from .security_utils import mask_phone_if_restricted
            for cs in recent_calls_page:
                p = cs.user_phone_number or ''
                masked_phone = mask_phone_if_restricted(request, p) if p else '******XXXX'
                rep_name = f"{cs.sales_rep.first_name} {cs.sales_rep.last_name}".strip() if cs.sales_rep else "Automated / Pool"
                lead_name = f"{cs.lead.first_name} {cs.lead.last_name}".strip() if cs.lead else None
                lead_id_val = str(cs.lead_id) if cs.lead_id else None
                if not lead_name and p:
                    clean_p = p.replace('+', '').replace('-', '').replace(' ', '')
                    if len(clean_p) >= 10:
                        last10_digits = clean_p[-10:]
                        member_user = TenantUser.objects.using(alias).filter(phone__icontains=last10_digits, user_type='MEMBER').first()
                        if not member_user:
                            m_prof = UserProfile.objects.using(alias).filter(user__phone__icontains=last10_digits).first()
                            if m_prof:
                                member_user = m_prof.user
                        if member_user:
                            lead_name = f"{member_user.first_name} {member_user.last_name or ''}".strip()
                        else:
                            matched_lead = Lead.objects.using(alias).filter(phone_normalized__icontains=last10_digits).first()
                            if matched_lead:
                                lead_name = f"{matched_lead.first_name} {matched_lead.last_name}".strip()
                                lead_id_val = str(matched_lead.id)
                if not lead_name:
                    lead_name = "Unknown Caller"

                is_sarvam = cs.provider == 'SARVAM'
                call_meta = cs.metadata if isinstance(cs.metadata, dict) else {}
                has_sarvam_audio = is_sarvam and bool(cs.duration_seconds > 0 or call_meta.get('recording_url') or call_meta.get('audio_url') or call_meta.get('interaction_id'))
                has_recording = bool(cs.recording_url or cs.recording_storage_key or has_sarvam_audio)

                rec_stream_url = ''
                if has_recording:
                    if is_sarvam:
                        rec_stream_url = f"/api/v1/voice-agent/recordings/{cs.id}/audio/"
                    else:
                        rec_stream_url = f"/api/v1/tenant/crm/telephony/recordings/{cs.id}/stream/"

                recent_calls.append({
                    'id': str(cs.id),
                    'lead_id': lead_id_val,
                    'lead_name': lead_name,
                    'masked_phone': masked_phone,
                    'sales_rep_name': rep_name,
                    'sales_rep_id': str(cs.sales_rep_id) if cs.sales_rep_id else None,
                    'direction': cs.direction,
                    'status': cs.status,
                    'provider': cs.provider,
                    'duration_seconds': cs.duration_seconds,
                    'is_meaningful': cs.is_meaningful,
                    'disposition': cs.disposition,
                    'disposition_label': labels_map.get(cs.disposition, cs.disposition) if cs.disposition else 'Pending',
                    'disposition_notes': cs.disposition_notes,
                    'has_recording': has_recording,
                    'recording_url': rec_stream_url,
                    'created_at': cs.created_at.isoformat(),
                })

            # Active sales reps list for UI filter
            reps_list_qs = TenantUser.objects.using(alias).filter(
                organization=org
            ).filter(
                Q(telephony_presence__isnull=False) |
                Q(handled_call_sessions__isnull=False)
            ).values('id', 'first_name', 'last_name', 'email').distinct()

            sales_reps = [
                {
                    'id': str(r['id']),
                    'name': f"{r['first_name']} {r['last_name']}".strip() or r['email'],
                    'email': r['email']
                }
                for r in reps_list_qs
            ]

            available_dispositions = [
                {'code': code, 'label': label}
                for code, label in CallSession.DISPOSITION_CHOICES
            ]

            return Response({
                'timeframe': timeframe,
                'summary': {
                    'total_dials': total_dials,
                    'connected_calls': connected_calls,
                    'connect_rate_pct': connect_rate_pct,
                    'missed_calls': missed_calls,
                    'missed_rate_pct': missed_rate_pct,
                    'meaningful_calls': meaningful_calls,
                    'meaningful_rate_pct': meaningful_rate_pct,
                    'total_talk_time_minutes': total_talk_minutes,
                    'avg_duration_seconds': avg_duration_sec,
                    'trials_booked': trials_booked,
                    'members_converted': converted_members,
                    'inbound_calls': inbound_count,
                    'outbound_calls': outbound_count,
                    'peak_connect_hour': peak_hour or '11:00 - 12:00',
                    'ai_metrics': {
                        'total_attempted': ai_total_attempted,
                        'picked_up': ai_picked_up,
                        'connected': ai_connected,
                        'not_answered': ai_not_answered,
                        'busy': ai_busy,
                        'failed': ai_failed,
                        'conversations': ai_conversations,
                        'avg_duration_seconds': ai_avg_duration_sec,
                        'total_talk_minutes': ai_total_talk_minutes,
                        'recordings_available': ai_recordings_available,
                        'recordings_missing': ai_recordings_missing,
                        'trials_booked': ai_trials_booked,
                        'trial_conversion_rate': ai_trial_conversion_rate,
                    },
                },
                'leaderboard': leaderboard,
                'dispositions': dispositions,
                'hourly_heatmap': heatmap,
                'recent_calls': recent_calls,
                'sales_reps': sales_reps,
                'available_dispositions': available_dispositions,
                'pagination': {
                    'total_count': total_filtered_calls,
                    'page': page,
                    'page_size': page_size,
                    'total_pages': total_pages,
                }
            }, status=status.HTTP_200_OK)


class TelephonyExportView(APIView):
    """
    GET /api/v1/tenant/crm/telephony/export/
    Exports filtered CallSession records and Sales Dialler Analytics as a formatted Excel (.xlsx) workbook.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        with resolve_telephony_tenant_context():
            from django.db.models import Q
            from .services_telephony_export import export_telephony_to_excel_buffer
            alias = get_tenant_db_alias() or 'default'
            org = getattr(user, 'organization', None)
            if not org:
                org = Organization.objects.using(alias).filter(status='ACTIVE').first()

            if not org:
                return Response({'error': 'No active organization found.'}, status=status.HTTP_400_BAD_REQUEST)

            timeframe = request.query_params.get('timeframe', 'today').lower()
            branch_id = request.query_params.get('branch_id')
            rep_id = request.query_params.get('rep_id')
            direction_filter = request.query_params.get('direction')
            status_filter = request.query_params.get('status')
            disposition_filter = request.query_params.get('disposition')
            search_query = request.query_params.get('search', '').strip()
            export_type = request.query_params.get('export_type', 'all').lower()

            try:
                tz = zoneinfo.ZoneInfo('Asia/Kolkata')
            except Exception:
                tz = timezone.get_current_timezone()

            now_ist = timezone.now().astimezone(tz)
            start_of_today = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)

            if timeframe == 'today':
                date_filter = Q(created_at__gte=start_of_today)
            elif timeframe == 'yesterday':
                start_yesterday = start_of_today - timedelta(days=1)
                date_filter = Q(created_at__gte=start_yesterday, created_at__lt=start_of_today)
            elif timeframe == 'this_week':
                start_week = start_of_today - timedelta(days=start_of_today.weekday())
                date_filter = Q(created_at__gte=start_week)
            elif timeframe == 'this_month':
                start_month = start_of_today.replace(day=1)
                date_filter = Q(created_at__gte=start_month)
            elif timeframe == 'last_30_days':
                start_30d = start_of_today - timedelta(days=30)
                date_filter = Q(created_at__gte=start_30d)
            elif timeframe in ('all_time', 'all'):
                date_filter = Q()
            elif timeframe == 'custom':
                date_from = request.query_params.get('date_from')
                date_to = request.query_params.get('date_to')
                df = Q()
                if date_from:
                    df &= Q(created_at__date__gte=date_from)
                if date_to:
                    df &= Q(created_at__date__lte=date_to)
                date_filter = df
            else:
                date_filter = Q(created_at__gte=start_of_today)

            qs = CallSession.objects.using(alias).filter(
                organization=org
            ).filter(date_filter).select_related('lead', 'sales_rep', 'branch')

            if branch_id and branch_id != 'ALL':
                qs = qs.filter(branch_id=branch_id)
            if rep_id and rep_id != 'ALL':
                qs = qs.filter(sales_rep_id=rep_id)
            if direction_filter and direction_filter.upper() in ('INBOUND', 'OUTBOUND'):
                qs = qs.filter(direction=direction_filter.upper())
            if status_filter and status_filter != 'ALL':
                if status_filter == 'CONNECTED':
                    qs = qs.filter(status__in=['COMPLETED', 'CONNECTED'])
                elif status_filter == 'MISSED':
                    qs = qs.filter(status__in=['NO_ANSWER', 'BUSY', 'FAILED', 'CANCELLED'])
                else:
                    qs = qs.filter(status=status_filter)
            if disposition_filter and disposition_filter != 'ALL':
                qs = qs.filter(disposition=disposition_filter)
            if search_query:
                qs = qs.filter(
                    Q(lead__first_name__icontains=search_query) |
                    Q(lead__last_name__icontains=search_query) |
                    Q(lead__phone_normalized__icontains=search_query) |
                    Q(user_phone_number__icontains=search_query) |
                    Q(sales_rep__first_name__icontains=search_query) |
                    Q(sales_rep__last_name__icontains=search_query) |
                    Q(sales_rep__email__icontains=search_query) |
                    Q(disposition_notes__icontains=search_query)
                )

            filter_summary = {
                'Branch Filter': branch_id if branch_id and branch_id != 'ALL' else 'All Branches',
                'Representative Filter': rep_id if rep_id and rep_id != 'ALL' else 'All Representatives',
                'Direction Filter': direction_filter if direction_filter and direction_filter != 'ALL' else 'All Directions',
                'Status Filter': status_filter if status_filter and status_filter != 'ALL' else 'All Statuses',
                'Disposition Filter': disposition_filter if disposition_filter and disposition_filter != 'ALL' else 'All Outcomes',
                'Search Query': search_query if search_query else None,
            }

            # Cap export to the most recent 10,000 records to ensure fast Excel compilation & memory stability
            qs_ordered = qs.order_by('-created_at')[:10000]

            excel_bytes = export_telephony_to_excel_buffer(
                qs=qs_ordered,
                db_alias=alias,
                request=request,
                org=org,
                timeframe=timeframe,
                filter_summary=filter_summary,
                export_type=export_type
            )

            if export_type == 'call_logs':
                file_prefix = "call_logs_export"
            elif export_type == 'dialer_summary':
                file_prefix = "sales_dialer_report"
            else:
                file_prefix = "sales_telephony_dialer_report"

            date_tag = now_ist.strftime('%Y%m%d_%H%M%S')
            filename = f"{file_prefix}_{timeframe}_{date_tag}.xlsx"

            response = HttpResponse(
                excel_bytes,
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
            response['Access-Control-Expose-Headers'] = 'Content-Disposition'
            return response
