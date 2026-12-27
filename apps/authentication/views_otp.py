"""
apps/authentication/views_otp.py — Phone Number OTP Generation & Verification Engine.

Provides passwordless authentication for both Web Portal and Mobile App.
Works out of the box in Development / Stub mode without requiring active SMS DLT vendor credentials.
When an SMS provider is configured, dispatches SMS via communication adapters.

Endpoints:
  POST /api/v1/auth/otp/send/    — Generate & send OTP (with 60s cooldown & 5min expiry)
  POST /api/v1/auth/otp/verify/  — Verify OTP & return JWT tokens + HttpOnly refresh cookie
"""

import re
import secrets
import hashlib
import logging
from datetime import datetime, timedelta
from django.utils import timezone
from django.conf import settings
from django.core.cache import cache
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny
from django.db import models

import json
import os
import requests

from apps.authentication.views import (
    _build_tenant_token,
    _build_login_response,
    _register_and_resolve_tenant,
    _get_default_route,
)

logger = logging.getLogger(__name__)

PHONE_REGEX = re.compile(r'^\+?[1-9]\d{7,14}$')

# Persistent Redis + In-Memory Dual OTP Store
_FALLBACK_OTP_STORE = {}
_REDIS_CLIENT = None

def _get_redis():
    global _REDIS_CLIENT
    if _REDIS_CLIENT is not None:
        return _REDIS_CLIENT
    try:
        import redis
        client = redis.Redis(
            host=os.getenv('REDIS_HOST', '127.0.0.1'),
            port=int(os.getenv('REDIS_PORT', 6379)),
            db=0,
            socket_timeout=2.0,
            decode_responses=False
        )
        client.ping()
        _REDIS_CLIENT = client
        return _REDIS_CLIENT
    except Exception as exc:
        logger.warning("[OTP STORE] Redis not available, using in-memory cache: %s", exc)
        return None


def normalize_phone(phone: str) -> str:
    """Sanitizes phone number into standard E.164 string format (+91...)."""
    if not phone:
        return ''
    digits = re.sub(r'\D', '', str(phone).strip())
    if not digits:
        return ''
    # If 10-digit Indian mobile number (e.g. 9820818798)
    if len(digits) == 10 and digits[0] in '6789':
        return f'+91{digits}'
    # If 11-digit starting with 0 (e.g. 09820818798)
    if len(digits) == 11 and digits.startswith('0') and digits[1] in '6789':
        return f'+91{digits[1:]}'
    # If 12-digit with country code 91 (e.g. 919820818798)
    if len(digits) == 12 and digits.startswith('91') and digits[2] in '6789':
        return f'+{digits}'
    # If duplicate country code / double prefix (e.g. +91 +919820818798 -> 91919820818798)
    if len(digits) >= 12 and digits[-10] in '6789':
        return f'+91{digits[-10:]}'
    return f'+{digits}'


def _generate_candidate_keys(phone: str, tenant_slug: str = '') -> list[str]:
    """Generates all plausible cache keys for phone and tenant to prevent lookup mismatches."""
    clean_digits = re.sub(r'\D', '', str(phone))
    last10 = clean_digits[-10:] if len(clean_digits) >= 10 else clean_digits
    e164 = f"+91{last10}" if len(last10) == 10 else f"+{clean_digits}"
    slug = (tenant_slug or 'default').lower().strip()

    keys = [
        f"sweat_otp_{slug}_{e164}",
        f"sweat_otp_{slug}_{last10}",
        f"sweat_otp_sweat_{e164}",
        f"sweat_otp_sweat_{last10}",
        f"sweat_otp_default_{e164}",
        f"sweat_otp_default_{last10}",
        f"sweat_otp_{e164}",
        f"sweat_otp_{last10}",
    ]
    # Remove duplicates while preserving order
    seen = set()
    return [k for k in keys if not (k in seen or seen.add(k))]


def _get_otp_record(phone: str, tenant_slug: str = '') -> dict | None:
    from datetime import datetime
    candidate_keys = _generate_candidate_keys(phone, tenant_slug)

    # 1. Try Redis first (survives Django server reloads and process restarts)
    r = _get_redis()
    if r:
        for k in candidate_keys:
            try:
                raw = r.get(k)
                if raw:
                    data = json.loads(raw.decode('utf-8'))
                    return {
                        'hash': data['hash'],
                        'expires_at': datetime.fromisoformat(data['expires_at']),
                        'attempts': int(data.get('attempts', 0)),
                        'last_sent': datetime.fromisoformat(data['last_sent']),
                        'otp_code': data.get('otp_code', ''),
                    }
            except Exception:
                pass

    # 2. Fallback to cache and in-memory store
    for k in candidate_keys:
        record = cache.get(k) or _FALLBACK_OTP_STORE.get(k)
        if record:
            return record

    return None


def _save_otp_record(phone: str, record: dict, tenant_slug: str = '', ttl_seconds: int = 300) -> None:
    candidate_keys = _generate_candidate_keys(phone, tenant_slug)
    ser = {
        'hash': record['hash'],
        'expires_at': record['expires_at'].isoformat() if hasattr(record['expires_at'], 'isoformat') else str(record['expires_at']),
        'attempts': record.get('attempts', 0),
        'last_sent': record['last_sent'].isoformat() if hasattr(record['last_sent'], 'isoformat') else str(record['last_sent']),
        'otp_code': record.get('otp_code', ''),
    }
    ser_json = json.dumps(ser)

    # 1. Save to Redis
    r = _get_redis()
    if r:
        for k in candidate_keys:
            try:
                r.set(k, ser_json, ex=ttl_seconds)
            except Exception as exc:
                logger.warning("[OTP REDIS SET ERROR] %s: %s", k, exc)

    # 2. Save to cache & fallback memory
    for k in candidate_keys:
        cache.set(k, record, timeout=ttl_seconds)
        _FALLBACK_OTP_STORE[k] = record


def _delete_otp_record(phone: str, tenant_slug: str = '') -> None:
    candidate_keys = _generate_candidate_keys(phone, tenant_slug)
    r = _get_redis()
    if r:
        for k in candidate_keys:
            try:
                r.delete(k)
            except Exception:
                pass
    for k in candidate_keys:
        cache.delete(k)
        _FALLBACK_OTP_STORE.pop(k, None)


def _resolve_tenant_and_db(request):
    """
    Resolves active tenant and database connection alias.
    If an explicit org_code / tenant_slug is provided, it fails closed if not found.
    """
    from apps.master.models_tenant import Tenant
    from config.routers import get_tenant_db_alias, set_tenant_db_alias

    explicit_org = (
        (request.headers.get('X-Tenant-Slug') if hasattr(request, 'headers') else None)
        or (request.headers.get('X-Org-Code') if hasattr(request, 'headers') else None)
        or request.META.get('HTTP_X_TENANT_SLUG')
        or request.META.get('HTTP_X_ORG_CODE')
        or (getattr(request, 'query_params', None) or getattr(request, 'GET', {})).get('tenant')
        or (getattr(request, 'query_params', None) or getattr(request, 'GET', {})).get('org_code')
        or (request.data.get('org_code') if hasattr(request, 'data') and isinstance(request.data, dict) else None)
        or (request.data.get('tenant_code') if hasattr(request, 'data') and isinstance(request.data, dict) else None)
        or (request.data.get('tenant_slug') if hasattr(request, 'data') and isinstance(request.data, dict) else None)
    )

    if explicit_org:
        clean_org = str(explicit_org).strip()
        tenant = Tenant.objects.using('default').filter(
            models.Q(slug__iexact=clean_org) | models.Q(code__iexact=clean_org),
            status='ACTIVE'
        ).first()
        if not tenant:
            return None, None
    else:
        # Default fallback only when no explicit organization code was supplied
        tenant = Tenant.objects.using('default').filter(
            models.Q(slug__iexact='sweat') | models.Q(code__iexact='sweat'),
            status='ACTIVE'
        ).first() or Tenant.objects.using('default').filter(status='ACTIVE').first()

    if not tenant:
        return None, None

    active_alias = get_tenant_db_alias()
    if active_alias:
        return active_alias, tenant

    alias = _register_and_resolve_tenant(tenant)
    set_tenant_db_alias(alias)
    return alias, tenant


def _dispatch_whatsapp_otp(phone: str, otp_code: str) -> dict:
    """
    Dispatches 6-digit OTP to user WhatsApp via Gupshup Enterprise API.
    Uses approved template: app_send_login_otp (ID: 3ab0455d-bd9f-4266-8e44-83b27daf054a)
    """
    api_key = getattr(settings, 'GUPSHUP_API_KEY', '') or os.getenv('GUPSHUP_API_KEY', '')
    source_number = getattr(settings, 'GUPSHUP_SOURCE_NUMBER', '') or os.getenv('GUPSHUP_SOURCE_NUMBER', '919136344868')
    template_id = getattr(settings, 'GUPSHUP_OTP_TEMPLATE_ID', '3ab0455d-bd9f-4266-8e44-83b27daf054a')

    clean_phone = re.sub(r'\D', '', str(phone or ''))
    if len(clean_phone) == 10:
        clean_phone = '91' + clean_phone

    if not api_key:
        logger.warning("[WHATSAPP OTP] Gupshup API key not configured; skipping WhatsApp dispatch.")
        return {'dispatched': False, 'reason': 'GUPSHUP_NOT_CONFIGURED'}

    url = 'https://api.gupshup.io/wa/api/v1/template/msg'
    headers = {
        'apikey': api_key,
        'Content-Type': 'application/x-www-form-urlencoded',
    }
    data = {
        'source': source_number,
        'destination': clean_phone,
        'template': json.dumps({
            'id': template_id,
            'params': [str(otp_code)]
        })
    }

    try:
        resp = requests.post(url, headers=headers, data=data, timeout=10)
        logger.info("[WHATSAPP OTP] Gupshup response for %s: %s (status %s)", clean_phone[:6] + '***', resp.text, resp.status_code)
        if resp.status_code in (200, 201, 202):
            res_json = resp.json() if resp.headers.get('content-type', '').startswith('application/json') else {}
            return {'dispatched': True, 'message_id': res_json.get('messageId'), 'status': res_json.get('status')}
        else:
            logger.error("[WHATSAPP OTP] Gupshup dispatch failed: %s", resp.text)
            return {'dispatched': False, 'error': resp.text, 'status_code': resp.status_code}
    except Exception as exc:
        logger.exception("[WHATSAPP OTP] Exception dispatching OTP: %s", exc)
        return {'dispatched': False, 'error': str(exc)}


# ---------------------------------------------------------------------------
# Email OTP (fallback for members who do not get the WhatsApp message, e.g. foreign numbers)
# ---------------------------------------------------------------------------
EMAIL_REGEX = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
_PLACEHOLDER_EMAIL_MARKERS = ('@sweatfit.local', '@member.sweat.local', '@test.com')


def _is_real_email(email) -> bool:
    e = str(email or '').strip().lower()
    return bool(e) and bool(EMAIL_REGEX.match(e)) and not any(m in e for m in _PLACEHOLDER_EMAIL_MARKERS)


def _mask_email(email: str) -> str:
    try:
        local, domain = str(email).split('@', 1)
        keep = local[:2] if len(local) > 2 else local[:1]
        return f"{keep}{'*' * max(len(local) - len(keep), 3)}@{domain}"
    except Exception:
        return ''


def _find_user_by_email(alias: str, email: str):
    """Active, login-allowed account with this (real) email; prefers accounts with a phone and recent logins."""
    from apps.tenant_core.models_users import TenantUser
    return (
        TenantUser.objects.using(alias)
        .filter(email__iexact=str(email).strip(), status='ACTIVE', is_login_allowed=True)
        .exclude(phone__isnull=True).exclude(phone='')
        .order_by(models.F('last_login_at').desc(nulls_last=True), '-created_at')
        .first()
    )


def _find_real_email_for_phone(alias: str, phone: str) -> str:
    """Real (non-placeholder) email of the active account holding this phone, or ''."""
    from apps.tenant_core.models_users import TenantUser
    digits = re.sub(r'\D', '', str(phone or ''))
    if len(digits) < 8:
        return ''
    q = models.Q(phone=phone) | models.Q(phone=digits) | models.Q(phone=f'+{digits}')
    if len(digits) >= 10:
        q |= models.Q(phone__endswith=digits[-10:])
    qs = (
        TenantUser.objects.using(alias)
        .filter(q, status='ACTIVE', is_login_allowed=True)
        .exclude(email__isnull=True).exclude(email='')
        .order_by(models.F('last_login_at').desc(nulls_last=True), '-created_at')
    )
    for u in qs[:5]:
        if _is_real_email(u.email):
            return u.email.strip()
    return ''


def _dispatch_email_otp(email: str, otp_code: str) -> dict:
    """Sends the login OTP by email using the configured SMTP account."""
    from django.core.mail import send_mail, get_connection
    subject = f'{otp_code} is your SWEAT login code'
    body = (
        f'Your SWEAT login code is {otp_code}.\n\n'
        'It is valid for 5 minutes. Do not share this code with anyone.\n\n'
        'If you did not try to sign in, you can ignore this email.\n\n'
        '- Team SWEAT'
    )
    try:
        sent = send_mail(
            subject,
            body,
            getattr(settings, 'DEFAULT_FROM_EMAIL', None),
            [email],
            fail_silently=False,
            connection=get_connection(timeout=10),
        )
        logger.info("[EMAIL OTP] Sent to %s (result %s)", _mask_email(email), sent)
        return {'dispatched': bool(sent)}
    except Exception as exc:
        logger.exception("[EMAIL OTP] Failed to send to %s: %s", _mask_email(email), exc)
        return {'dispatched': False, 'error': str(exc)}


class SendOTPView(APIView):
    """
    POST /api/v1/auth/otp/send/
    Generates a secure 6-digit OTP for the given phone number with a 5-minute expiry.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        raw_phone = request.data.get('phone') or request.data.get('mobile') or request.data.get('identifier')
        email_login = None
        if raw_phone and '@' in str(raw_phone):
            # Login with email: the code is emailed and keyed to the account's phone,
            # so verify works with either the email or the phone.
            email_login = str(raw_phone).strip().lower()
            if not _is_real_email(email_login):
                return Response(
                    {'success': False, 'error': 'Please enter a valid email address.', 'code': 'INVALID_EMAIL'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            e_alias, e_tenant = _resolve_tenant_and_db(request)
            if not e_alias or not e_tenant:
                return Response(
                    {'success': False, 'error': 'Studio tenant service is temporarily unavailable.', 'code': 'TENANT_UNAVAILABLE'},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            e_user = _find_user_by_email(e_alias, email_login)
            if not e_user:
                return Response(
                    {
                        'success': False,
                        'error': 'No account found with this email. Please sign in with your mobile number or contact the studio.',
                        'code': 'EMAIL_NOT_REGISTERED',
                    },
                    status=status.HTTP_404_NOT_FOUND,
                )
            raw_phone = e_user.phone
        phone = normalize_phone(raw_phone)

        if not phone or not PHONE_REGEX.match(phone):
            return Response(
                {
                    'success': False,
                    'error': 'Invalid phone number. Please provide a valid 10-digit mobile number.',
                    'code': 'INVALID_PHONE',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Validate organization code if provided
        raw_org = request.data.get('org_code') or request.data.get('tenant_code') or request.data.get('tenant_slug')
        alias, tenant = _resolve_tenant_and_db(request)
        if raw_org and not tenant:
            return Response(
                {
                    'success': False,
                    'error': f"Organization '{raw_org}' not found or is currently inactive.",
                    'code': 'ORGANIZATION_NOT_FOUND',
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        now = timezone.now()
        tenant_slug = (getattr(tenant, 'slug', '') or getattr(tenant, 'code', '')) if tenant else 'default'
        existing = _get_otp_record(phone, tenant_slug=tenant_slug)

        # 60-second cooldown protection against spamming
        if existing and 'last_sent' in existing:
            elapsed = (now - existing['last_sent']).total_seconds()
            if elapsed < 60:
                retry_after = int(60 - elapsed)
                return Response(
                    {
                        'success': False,
                        'error': f'Please wait {retry_after} seconds before requesting a new OTP.',
                        'code': 'COOLDOWN_ACTIVE',
                        'retry_after_seconds': retry_after,
                    },
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )

        # Generate 6-digit cryptographic numeric OTP
        otp_code = str(secrets.randbelow(900000) + 100000)
        otp_hash = hashlib.sha256(otp_code.encode('utf-8')).hexdigest()

        record = {
            'hash': otp_hash,
            'expires_at': now + timedelta(minutes=5),
            'attempts': 0,
            'last_sent': now,
        }
        _save_otp_record(phone, record, tenant_slug=tenant_slug, ttl_seconds=300)

        # Log OTP clearly on server console for developers / testing
        logger.info("[OTP GENERATION] Tenant: %s | Phone: %s -> OTP: %s (Expires in 5 mins)", tenant_slug, phone, otp_code)
        print(f"\n=======================================================")
        print(f"[DEV OTP GENERATED] Tenant: {tenant_slug} | Phone: {phone} | OTP: {otp_code}")
        print(f"=======================================================\n")

        # Static-OTP test target(s): skip the REAL WhatsApp send for configured target phone(s),
        # so a real member is not pinged with an OTP while we test their account with the fallback
        # code. Reads the same Redis config used by the verify-side bypass.
        _skip_real_send = False
        try:
            import json as _json_sup, re as _re_sup
            _r_sup = _get_redis()
            _raw_sup = _r_sup.get('sweat_dynamic_fallback_otp') if _r_sup else None
            if _raw_sup:
                _fb_sup = _json_sup.loads(_raw_sup if isinstance(_raw_sup, str) else _raw_sup.decode())
                if _fb_sup.get('is_enabled') and _fb_sup.get('target_phone'):
                    _targets_sup = [_re_sup.sub(r'\D', '', p)[-10:] for p in str(_fb_sup['target_phone']).split(',') if p.strip()]
                    if _re_sup.sub(r'\D', '', str(phone))[-10:] in _targets_sup:
                        _skip_real_send = True
        except Exception:
            _skip_real_send = False

        # Dispatch genuine WhatsApp message via Gupshup BpcUAT (unless suppressed for a test target)
        email_result = {'dispatched': False}
        email_target = ''
        if _skip_real_send:
            logger.info("[OTP SUPPRESS] Real send skipped for test target %s (static fallback OTP active)", phone)
            dispatch_result = {'dispatched': False, 'suppressed': True}
        elif email_login:
            dispatch_result = {'dispatched': False, 'skipped': 'EMAIL_LOGIN'}
            email_target = email_login
            email_result = _dispatch_email_otp(email_target, otp_code)
        else:
            dispatch_result = _dispatch_whatsapp_otp(phone, otp_code)
            # Email fallback: WhatsApp failed, or a non-Indian number (WhatsApp delivery abroad is unreliable)
            if not dispatch_result.get('dispatched') or not phone.startswith('+91'):
                try:
                    f_alias, _f_tenant = _resolve_tenant_and_db(request)
                    email_target = _find_real_email_for_phone(f_alias, phone) if f_alias else ''
                except Exception as exc:
                    logger.warning("[EMAIL OTP] Fallback email lookup failed for %s: %s", phone, exc)
                    email_target = ''
                if email_target:
                    email_result = _dispatch_email_otp(email_target, otp_code)

        wa_ok = bool(dispatch_result.get('dispatched'))
        email_ok = bool(email_result.get('dispatched'))
        masked = _mask_email(email_target) if email_ok else ''
        if wa_ok and email_ok:
            message = f'OTP sent to your WhatsApp and to your email {masked}.'
        elif email_ok:
            message = f'OTP sent to your email {masked}.'
        elif wa_ok:
            message = 'OTP sent successfully to your WhatsApp.'
        elif email_login:
            message = 'We could not send the email right now. Please try again in a minute.'
        else:
            message = 'OTP generated successfully.'

        response_data = {
            'success': True,
            'message': message,
            'phone': phone if not email_login else '',
            'org_code': tenant_slug,
            'retry_after_seconds': 60,
            'whatsapp_dispatched': wa_ok,
            'email_dispatched': email_ok,
            'channel': 'EMAIL' if (email_ok and not wa_ok) else ('WHATSAPP+EMAIL' if (email_ok and wa_ok) else 'WHATSAPP'),
        }
        if masked:
            response_data['email_masked'] = masked
        if dispatch_result.get('message_id'):
            response_data['whatsapp_message_id'] = dispatch_result.get('message_id')

        # For production security, do not expose plaintext OTP in response payload
        # (OTP is dispatched exclusively via Gupshup WhatsApp)

        return Response(response_data, status=status.HTTP_200_OK)


class VerifyOTPView(APIView):
    """
    POST /api/v1/auth/otp/verify/
    Verifies the submitted 6-digit OTP and authenticates the member/user.
    Returns JWT access & refresh tokens and sets the HttpOnly refresh cookie.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        raw_phone = request.data.get('phone') or request.data.get('mobile') or request.data.get('identifier')
        otp_input = str(request.data.get('otp') or '').strip()
        pinned_user_id = None
        if raw_phone and '@' in str(raw_phone):
            # Login with email: map to the account's phone (the OTP is keyed to it) and pin that account.
            v_email = str(raw_phone).strip().lower()
            v_alias, v_tenant = _resolve_tenant_and_db(request)
            v_user = _find_user_by_email(v_alias, v_email) if (v_alias and v_tenant and _is_real_email(v_email)) else None
            if not v_user:
                return Response(
                    {'success': False, 'error': 'No account found with this email.', 'code': 'EMAIL_NOT_REGISTERED'},
                    status=status.HTTP_404_NOT_FOUND,
                )
            pinned_user_id = v_user.pk
            raw_phone = v_user.phone
        phone = normalize_phone(raw_phone)

        if not phone:
            return Response(
                {
                    'success': False,
                    'error': 'Phone number is required.',
                    'code': 'MISSING_PHONE',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not otp_input or len(otp_input) != 6:
            return Response(
                {
                    'success': False,
                    'error': 'A valid 6-digit OTP is required.',
                    'code': 'INVALID_OTP_FORMAT',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # -------------------------------------------------------------------
        # Resolve Tenant & Scoped OTP Record
        # -------------------------------------------------------------------
        raw_org = request.data.get('org_code') or request.data.get('tenant_code') or request.data.get('tenant_slug')
        alias, tenant = _resolve_tenant_and_db(request)
        if raw_org and not tenant:
            return Response(
                {
                    'success': False,
                    'error': f"Organization '{raw_org}' not found or is currently inactive.",
                    'code': 'ORGANIZATION_NOT_FOUND',
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        if not alias or not tenant:
            return Response(
                {
                    'success': False,
                    'error': 'Studio tenant service is temporarily unavailable.',
                    'code': 'TENANT_UNAVAILABLE',
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        tenant_slug = (getattr(tenant, 'slug', '') or getattr(tenant, 'code', '')) if tenant else 'default'
        now = timezone.now()
        record = _get_otp_record(phone, tenant_slug=tenant_slug)

        # Developer master override in DEBUG mode (e.g. 123456)
        is_dev_override = getattr(settings, 'DEBUG', False) and otp_input == '123456'

        # Check dynamic database & Redis driven fallback OTP toggle
        is_dynamic_fallback = False
        fb_candidates = []

        # 1. Check Redis first (fastest and cross-process)
        try:
            r = _get_redis()
            if r:
                raw_fb = r.get('sweat_dynamic_fallback_otp')
                if raw_fb:
                    fb_candidates.append(json.loads(raw_fb.decode('utf-8')))
        except Exception as e:
            logger.debug("[REDIS FALLBACK OTP CHECK] Note: %s", e)

        # 2. Check tenant OrganizationSettings in DB
        try:
            from apps.tenant_core.models_govern import OrganizationSettings
            for s_obj in OrganizationSettings.objects.using(alias).all():
                if isinstance(s_obj.membership_config, dict):
                    fb = s_obj.membership_config.get('fallback_otp')
                    if isinstance(fb, dict) and fb.get('is_enabled'):
                        fb_candidates.append(fb)
        except Exception as e:
            logger.warning("[FALLBACK OTP CHECK] Failed to inspect fallback OTP in DB: %s", e)

        # Evaluate candidate configs
        clean_sub = re.sub(r'\D', '', str(phone))[-10:]
        for fb_cfg in fb_candidates:
            if not fb_cfg.get('is_enabled'):
                continue
            exp_str = fb_cfg.get('expires_at')
            is_active_window = True
            if exp_str:
                try:
                    exp_dt = datetime.fromisoformat(str(exp_str))
                    if timezone.is_naive(exp_dt):
                        exp_dt = timezone.make_aware(exp_dt)
                    if now > exp_dt:
                        is_active_window = False
                except Exception:
                    pass

            target_p = fb_cfg.get('target_phone')
            phone_matches = True
            if target_p:
                allowed_targets = [re.sub(r'\D', '', p.strip())[-10:] for p in str(target_p).split(',') if p.strip()]
                phone_matches = (clean_sub in allowed_targets)

            active_code = str(fb_cfg.get('fallback_code', '')).strip()
            if is_active_window and phone_matches and active_code and (otp_input == active_code):
                is_dynamic_fallback = True
                logger.info("[DYNAMIC FALLBACK OTP] Authorized dynamic fallback OTP verified for %s (tenant: %s)", phone, alias)
                break

        is_authorized_bypass = is_dev_override or is_dynamic_fallback

        if not record and not is_authorized_bypass:
            return Response(
                {
                    'success': False,
                    'error': 'No active OTP found for this phone number or it has expired. Please request a new OTP.',
                    'code': 'NO_ACTIVE_OTP',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if record and not is_authorized_bypass:
            # Check expiry
            if now > record['expires_at']:
                _delete_otp_record(phone, tenant_slug=tenant_slug)
                return Response(
                    {
                        'success': False,
                        'error': 'OTP has expired. Please request a new OTP.',
                        'code': 'OTP_EXPIRED',
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Check maximum verification attempts (max 5)
            if record.get('attempts', 0) >= 5:
                _delete_otp_record(phone, tenant_slug=tenant_slug)
                return Response(
                    {
                        'success': False,
                        'error': 'Maximum verification attempts exceeded. Please request a new OTP.',
                        'code': 'MAX_ATTEMPTS_EXCEEDED',
                    },
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )

            # Check hash match
            submitted_hash = hashlib.sha256(otp_input.encode('utf-8')).hexdigest()
            if submitted_hash != record['hash'] and not is_authorized_bypass:
                record['attempts'] = record.get('attempts', 0) + 1
                _save_otp_record(phone, record, tenant_slug=tenant_slug, ttl_seconds=300)
                remaining = 5 - record['attempts']
                return Response(
                    {
                        'success': False,
                        'error': f'Invalid OTP. {remaining} attempt(s) remaining.',
                        'code': 'INVALID_OTP',
                        'attempts_remaining': remaining,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # OTP verified successfully -> consume it
            _delete_otp_record(phone, tenant_slug=tenant_slug)

        # -------------------------------------------------------------------
        # Resolve Tenant & User Account
        # -------------------------------------------------------------------
        alias, tenant = _resolve_tenant_and_db(request)
        if not alias or not tenant:
            return Response(
                {
                    'success': False,
                    'error': 'Studio tenant service is temporarily unavailable.',
                    'code': 'TENANT_UNAVAILABLE',
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        from apps.tenant_core.models_users import TenantUser
        from apps.tenant_core.models_rbac import Role, RoleAssignment
        from apps.tenant_core.models_crm import UserProfile, Lead, LeadSource
        from apps.tenant_core.models_memberships import Membership
        from apps.tenant_core.services_crm import CRMLeadService

        # Match user by phone formats
        phone_digits = re.sub(r'\D', '', str(phone))
        phone_10_digit = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits
        phone_e164 = f"+91{phone_10_digit}" if len(phone_10_digit) == 10 else phone
        phone_no_plus = phone_e164.replace('+', '')

        # Annotate membership existence to prioritize genuine accounts holding active packages
        has_active_mem = models.Exists(
            Membership.objects.using(alias).filter(
                user_profile__user=models.OuterRef('pk'),
                status__in=['ACTIVE', 'FROZEN'],
            )
        )
        has_any_mem = models.Exists(
            Membership.objects.using(alias).filter(
                user_profile__user=models.OuterRef('pk'),
            )
        )

        user = (
            TenantUser.objects.using(alias)
            .filter(
                models.Q(phone=phone)
                | models.Q(phone=phone_e164)
                | models.Q(phone=phone_no_plus)
                | models.Q(phone=phone_10_digit)
                | models.Q(phone__endswith=phone_10_digit)
            )
            .annotate(
                has_active_mem=has_active_mem,
                has_any_mem=has_any_mem,
            )
            .order_by(
                # 1. Never pick an inactive/blocked row if an active login-allowed row exists
                models.Case(
                    models.When(status='ACTIVE', is_login_allowed=True, then=0),
                    default=1,
                ),
                # 2. Prefer account holding active/frozen memberships
                models.Case(
                    models.When(has_active_mem=True, then=0),
                    default=1,
                ),
                # 3. Prefer account holding any historical memberships
                models.Case(
                    models.When(has_any_mem=True, then=0),
                    default=1,
                ),
                # 4. Prefer genuine MEMBER account over LEAD/Trial accounts
                models.Case(
                    models.When(user_type='MEMBER', then=0),
                    default=1,
                ),
                # 5. Prefer genuine personal email over placeholder (@sweatfit.local, @member.sweat.local, @test.com)
                models.Case(
                    models.When(
                        ~models.Q(email__contains='@sweatfit.local')
                        & ~models.Q(email__contains='@member.sweat.local')
                        & ~models.Q(email__contains='@test.com'),
                        then=0,
                    ),
                    default=1,
                ),
                # 6. Prefer account with previous login history
                models.F('last_login_at').desc(nulls_last=True),
                '-created_at',
            )
            .select_related('home_branch')
            .first()
        )
        if pinned_user_id:
            user = TenantUser.objects.using(alias).select_related('home_branch').filter(pk=pinned_user_id).first() or user

        from apps.tenant_core.models_org import Organization, Branch
        org = Organization.objects.using(alias).first()

        # If user does not exist, auto-provision a LEAD account.
        # A brand-new phone (no existing account) is a prospect, NOT a paying member -- real
        # members already have an account from their purchase. Creating these as MEMBER wrongly
        # showed trial leads as members and broke the trial flow. They are provisioned as LEAD
        # (same as the claim-free-trial flow) and _get_or_create_user_profile's promote-only
        # self-heal upgrades them to MEMBER automatically once they hold an active membership.
        if not user:
            clean_digits = re.sub(r'\D', '', phone)
            base_username = f"member_{clean_digits[-10:]}"
            username = base_username
            counter = 1
            while TenantUser.objects.using(alias).filter(username__iexact=username).exists():
                username = f"{base_username}_{counter}"
                counter += 1

            default_branch = Branch.objects.using(alias).filter(status='ACTIVE').first()

            user = TenantUser.objects.using(alias).create(
                organization=org,
                username=username,
                email=f"{clean_digits[-10:]}@member.sweat.local",
                phone=phone,
                first_name="Member",
                last_name=clean_digits[-4:],
                display_name=f"Member {clean_digits[-4:]}",
                home_branch=default_branch,
                user_type='LEAD',
                status='ACTIVE',
                is_login_allowed=True,
            )
            user.set_unusable_password()
            user.save(using=alias)

            # Assign MEMBER Role
            member_role = Role.objects.using(alias).filter(code='MEMBER').first()
            if not member_role:
                member_role = Role.objects.using(alias).create(
                    organization=org,
                    code='MEMBER',
                    name='Studio Member',
                    scope='BRANCH',
                    is_system=True,
                    is_active=True,
                )

            RoleAssignment.objects.using(alias).create(
                user=user,
                role=member_role,
                branch=default_branch,
                is_active=True,
            )

        # If user was in INVITED state, OTP verification serves as phone activation
        if user.status == 'INVITED':
            user.status = 'ACTIVE'
            user.is_login_allowed = True
            user.phone_verified_at = now
            user.save(using=alias, update_fields=['status', 'is_login_allowed', 'phone_verified_at'])

        # Self-heal Oct-2026 migration accounts. The migration bulk-archived ~39k member rows
        # (status=ARCHIVED, is_login_allowed=False, synthetic @sweatfitwellness.local email, no
        # membership). Such a member can neither log in nor sign up fresh on their own number.
        # The resolver above always prefers an ACTIVE/login-allowed row, so reaching here with an
        # ARCHIVED user means this archived record is the ONLY account on the phone (duplicate
        # cases already resolved to the real active account). Revive it on successful OTP instead
        # of dead-ending. Scoped tightly (archived + login-blocked + placeholder email + zero
        # memberships) so genuinely blocked/banned accounts (BLOCKED/DEACTIVATED/SUSPENDED, real
        # email) are never auto-revived.
        if (
            user.status == 'ARCHIVED'
            and not user.is_login_allowed
            and (user.email or '').endswith('@sweatfitwellness.local')
            and not Membership.objects.using(alias).filter(user_profile__user=user).exists()
        ):
            user.status = 'ACTIVE'
            user.is_login_allowed = True
            if not user.phone_verified_at:
                user.phone_verified_at = now
            user.save(using=alias, update_fields=['status', 'is_login_allowed', 'phone_verified_at'])
            logger.info("Self-healed archived migration account on OTP login: user_id=%s", user.id)

        # Verify active status
        if user.status not in ('ACTIVE',) or not user.is_login_allowed:
            return Response(
                {
                    'success': False,
                    'error': 'Your account is inactive or blocked. Please contact support.',
                    'code': 'ACCOUNT_INACTIVE',
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        # Ensure UserProfile exists
        profile = UserProfile.objects.using(alias).filter(user=user).first()
        if not profile:
            profile = UserProfile.objects.using(alias).create(
                user=user,
                member_number=None,
                first_name_snapshot=user.first_name,
                last_name_snapshot=user.last_name,
                preferred_branch=user.home_branch,
                member_status='ACTIVE',
                member_type='TRIAL',
                acquisition_source='PORTAL_OTP',
            )

        # Update last login timestamp
        user.last_login_at = now
        user.save(using=alias, update_fields=['last_login_at'])

        # Record Member Portal OTP Login in canonical ActivityAuditLog
        try:
            from apps.tenant_core.audit_engine import UnifiedAuditEngine
            UnifiedAuditEngine.record_activity(
                action_code='PORTAL.LOGIN',
                action_category='AUTHENTICATION',
                action_verb='signed in via OTP',
                module='MEMBER_PORTAL',
                submodule='AUTHENTICATION',
                entity_type='TenantUser',
                entity_id=str(user.id),
                entity_name=f"{user.first_name} {user.last_name}".strip() or user.phone or user.email,
                actor_user=user,
                actor_type='MEMBER',
                actor_role='MEMBER',
                branch=user.home_branch,
                source_channel='MEMBER_PORTAL',
                result='SUCCESS',
                event_description=f"Member {f'{user.first_name} {user.last_name}'.strip() or phone} signed in to Member Portal via OTP.",
                request=request,
                db_alias=alias,
            )
        except Exception:
            pass

        # Issue JWT tokens (Access + Refresh)
        tokens = _build_tenant_token(user, tenant, alias)

        user_data = {
            'id': str(user.id),
            'email': user.email,
            'first_name': user.first_name,
            'last_name': user.last_name,
            'phone': user.phone or phone,
            'role': 'member',
            'role_code': 'MEMBER',
            'member_number': getattr(profile, 'member_number', '') or '',
            'avatar_url': getattr(user, 'avatar_url', '') or '',
            'home_branch': {
                'id': str(user.home_branch.id) if user.home_branch else None,
                'name': user.home_branch.name if user.home_branch else 'SWEAT Studio',
            } if user.home_branch else None,
        }

        default_route = _get_default_route('tenant', [user.user_type or 'MEMBER'])

        return _build_login_response(
            refresh=tokens,
            user_type='tenant',
            user_data=user_data,
            extra={
                'success': True,
                'message': 'OTP verified successfully. Login granted.',
                'refresh': str(tokens),
                'default_route': default_route,
                'tokens': {
                    'access': str(tokens.access_token),
                    'refresh': str(tokens),
                },
            },
            request=request,
        )
