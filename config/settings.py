"""
Django settings for PerformanceOS — Phase 1 Layer 1 Foundation.
Multi-tenant Architecture:
  - Master/Control DB: platform IAM, tenant registry, SaaS billing, marketplace, provisioning
  - Dedicated Tenant DB: per-tenant org/branch hierarchy, RBAC, privacy, audit
"""

import os
import sys
from datetime import timedelta
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / '.env', override=True)

# ---------------------------------------------------------------------------
# Security — Critical settings validated at startup
# ---------------------------------------------------------------------------
SECRET_KEY = os.getenv('SECRET_KEY', '')
_INSECURE_KEY_PREFIXES = ('django-insecure-', 'insecure-', 'dev-key', 'change-me')

# Validate SECRET_KEY in production
DEBUG = os.getenv('DEBUG', 'False').lower() in ('true', '1', 't')

if not DEBUG:
    if not SECRET_KEY:
        raise RuntimeError(
            'FATAL: SECRET_KEY environment variable is not set. '
            'Generate a strong key with: python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"'
        )
    if any(SECRET_KEY.startswith(p) for p in _INSECURE_KEY_PREFIXES):
        raise RuntimeError(
            'FATAL: SECRET_KEY appears to be an insecure development key. '
            'Set a strong, unique SECRET_KEY in production.'
        )

# TimeWatch / Turnstile Edge Service Integration
EDGE_SERVICE_API_KEY = os.getenv('EDGE_SERVICE_API_KEY', '')

# TimeWatch TWAPI 2.0 gateway (HT-Series face/QR turnstiles). The key is sensitive and must
# only be set in the environment — never commit it. Base URL defaults to the live gateway.
TIMEWATCH_API_BASE_URL = os.getenv('TIMEWATCH_API_BASE_URL', 'http://156.238.99.79:9600/TimeWatchAPI/')
TIMEWATCH_API_KEY = os.getenv('TIMEWATCH_API_KEY', '')
# Master switch for the registration half (AddUser/DeleteUser writes to live turnstiles).
# OFF by default — must be explicitly enabled per environment after the one-member test.
TIMEWATCH_REGISTRATION_ENABLED = os.getenv('TIMEWATCH_REGISTRATION_ENABLED', 'false').lower() in ('true', '1', 't', 'yes')
# Device UserIDs we assign start above the legacy iDMS small-int range to avoid collisions.
TIMEWATCH_USER_ID_BASE = int(os.getenv('TIMEWATCH_USER_ID_BASE', '100001'))
GATE_OFFLINE_ALERT_MIN = int(os.getenv('GATE_OFFLINE_ALERT_MIN', '5'))

# --- Partial-payment membership access ---------------------------------------------------
# When ON (default), a membership activated against a not-fully-paid order is activated with a
# flat entitlement cap: the member can use up to PARTIAL_PAYMENT_ENTITLEMENT_CAP sessions/credits
# immediately, and the full package allocation is restored automatically once the balance is paid.
# When OFF, membership activation blocks until the order is fully paid (legacy policy behaviour).
PARTIAL_PAYMENT_ACCESS_ENABLED = os.getenv('PARTIAL_PAYMENT_ACCESS_ENABLED', 'true').lower() in ('true', '1', 't', 'yes')
PARTIAL_PAYMENT_ENTITLEMENT_CAP = int(os.getenv('PARTIAL_PAYMENT_ENTITLEMENT_CAP', '12'))
# Credit-based packages (CREDIT_WALLET) use several credits per class: separate cap in credits.
PARTIAL_PAYMENT_CREDIT_CAP = int(os.getenv('PARTIAL_PAYMENT_CREDIT_CAP', '26'))
PARQ_AUTO_LINK_DAYS = int(os.getenv('PARQ_AUTO_LINK_DAYS', '30'))

if not DEBUG:
    # Production security defaults (enforced when DEBUG is False)
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    USE_X_FORWARDED_HOST = True
    USE_X_FORWARDED_PORT = True
    SECURE_SSL_REDIRECT = os.getenv('SECURE_SSL_REDIRECT', 'True').lower() in ('true', '1', 't')
    SESSION_COOKIE_SECURE = os.getenv('SESSION_COOKIE_SECURE', 'True').lower() in ('true', '1', 't')
    CSRF_COOKIE_SECURE = os.getenv('CSRF_COOKIE_SECURE', 'True').lower() in ('true', '1', 't')
    SECURE_HSTS_SECONDS = int(os.getenv('SECURE_HSTS_SECONDS', '31536000'))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_BROWSER_XSS_FILTER = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
else:
    # In development: fall back to a dev default but warn loudly
    if not SECRET_KEY:
        SECRET_KEY = 'dev-only-insecure-key-do-not-use-in-production'
        import warnings
        warnings.warn(
            'WARNING: No SECRET_KEY set in .env — using dev fallback. '
            'This is NOT acceptable in production.',
            stacklevel=2,
        )

if DEBUG:
    ALLOWED_HOSTS = ['*']
else:
    allowed_list = [
        h.strip()
        for h in os.getenv('ALLOWED_HOSTS', 'localhost,127.0.0.1,testserver').split(',')
        if h.strip()
    ]
    prod_defaults = ['localhost', '127.0.0.1', 'testserver', 'api.sweatfitwellness.com', 'crm.sweatfitwellness.com', '.sweatfitwellness.com']
    ALLOWED_HOSTS = list(dict.fromkeys(allowed_list + prod_defaults))

# ---------------------------------------------------------------------------
# Application definition
# ---------------------------------------------------------------------------
DJANGO_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
]

THIRD_PARTY_APPS = [
    'rest_framework',
    'rest_framework_simplejwt',
    'rest_framework_simplejwt.token_blacklist',
    'corsheaders',
    'drf_spectacular',
]

LOCAL_APPS = [
    'apps.master',           # Master/Control plane (41 tables)
    'apps.tenant_core',      # Dedicated Tenant DB schema (28 tables)
    'apps.authentication',   # JWT auth for platform + tenant users
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    # Correlation ID propagation — must come before TenantDatabaseMiddleware
    'config.middleware.CorrelationIDMiddleware',
    # Tenant DB routing middleware — resolves active tenant from verified JWT
    'config.tenant_middleware.TenantDatabaseMiddleware',
    # Universal catch-all CRM mutation audit middleware — ensures zero blind spots across all modules
    'apps.tenant_core.middleware_activity_audit.UniversalMutationAuditMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

# ---------------------------------------------------------------------------
# Databases — Master DB + Dynamic Tenant DB Support
# ---------------------------------------------------------------------------
_master_db_url = os.getenv('MASTER_DATABASE_URL', os.getenv('DATABASE_URL', ''))
if not _master_db_url:
    raise RuntimeError(
        'FATAL: MASTER_DATABASE_URL (or DATABASE_URL) environment variable is not set.'
    )

import urllib.parse as _urlparse
_parsed = _urlparse.urlparse(_master_db_url)

DATABASES = {
    # Master / Control Plane DB — platform IAM, tenant registry, billing
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': _parsed.path.lstrip('/') or 'fitness_master',
        'USER': _parsed.username or 'postgres',
        'PASSWORD': _parsed.password or '',
        'HOST': _parsed.hostname or 'localhost',
        'PORT': _parsed.port or 5432,
        'OPTIONS': {
            'connect_timeout': 10,
            'options': '-c statement_timeout=30000',  # 30s query timeout
        },
        'CONN_MAX_AGE': int(os.getenv('DB_CONN_MAX_AGE', '60')),
    },
}

# In test mode, register a dedicated tenant test database alias ('tenant_test')
# so Django's test runner creates both Master and Tenant schemas in isolation.
# Master DB protection is strictly preserved: MasterRouter routes master models to 'default',
# TenantRouter routes tenant models to 'tenant_test', and cross-migrations remain blocked.
if 'test' in sys.argv:
    DATABASES['tenant_test'] = {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'fitness_tenant',
        'USER': _parsed.username or 'postgres',
        'PASSWORD': _parsed.password or '',
        'HOST': _parsed.hostname or 'localhost',
        'PORT': _parsed.port or 5432,
        'TEST': {
            'NAME': 'test_fitness_tenant',
        },
    }
    DATABASES['tenant_other'] = {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'fitness_tenant_other',
        'USER': _parsed.username or 'postgres',
        'PASSWORD': _parsed.password or '',
        'HOST': _parsed.hostname or 'localhost',
        'PORT': _parsed.port or 5432,
        'TEST': {
            'NAME': 'test_fitness_tenant_other',
        },
    }

# Database routing — master models → default, tenant models → dynamic alias
DATABASE_ROUTERS = ['config.routers.MasterRouter', 'config.routers.TenantRouter']

# ---------------------------------------------------------------------------
# Custom Auth — Platform uses platform_users, Tenant uses tenant users
# AUTH_USER_MODEL is used only for Django admin / session internals
# ---------------------------------------------------------------------------
AUTH_USER_MODEL = 'master.PlatformUser'

AUTHENTICATION_BACKENDS = [
    'apps.authentication.backends.EmailOrUsernameModelBackend',
    'django.contrib.auth.backends.ModelBackend',
]

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator', 'OPTIONS': {'min_length': 10}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LOGIN_REDIRECT_URL = '/admin/'
LOGOUT_REDIRECT_URL = '/admin/login/'
FRONTEND_URL = os.getenv('FRONTEND_URL', 'https://crm.sweatfitwellness.com' if not DEBUG else 'http://localhost:5173')
BACKEND_PUBLIC_URL = os.getenv('BACKEND_PUBLIC_URL', 'https://api.sweatfitwellness.com' if not DEBUG else 'http://localhost:8000').rstrip('/')
META_REDIRECT_URI = os.getenv('META_REDIRECT_URI', '').strip()
PRIVACY_CONTACT_EMAIL = os.getenv('PRIVACY_CONTACT_EMAIL', '').strip()

# ---------------------------------------------------------------------------
# Body scan (member assessments)
# ---------------------------------------------------------------------------
# fal.ai hosts the pose model used to derive posture geometry from the four baseline
# captures. With no key configured the assessment flow still stores the photos and records
# the scan as UNAVAILABLE — it never falls back to placeholder measurements.
# Provider for the assessment body scan:
#   'local' — MediaPipe BlazePose on this server. Free, unlimited, and the member's
#             photographs never leave the machine. Needs requirements-bodyscan.txt and a
#             pose_landmarker .task file.
#   'fal'   — fal.ai hosted SAM 3D Body. Costs per call and uploads the capture.
BODY_SCAN_PROVIDER = os.getenv('BODY_SCAN_PROVIDER', 'local').strip().lower()
BODY_SCAN_LOCAL_MODEL_PATH = os.getenv(
    'BODY_SCAN_LOCAL_MODEL_PATH',
    str(BASE_DIR / 'models' / 'pose_landmarker_lite.task'),
).strip()

# Transformation preview. 'morph' warps the member's own pixels (free, identity-safe by
# construction); 'fal' sends the capture to a hosted editor. Either way the rendered image is
# verified against the baseline pose before it is shown.
# Per-action permission checks on assessments. Off by default: a tenant that has not had the
# assessment permission codes granted to its coaching roles would lose access the moment this
# turned on. See apps/tenant_core/management/commands/provision_assessment_rbac.py.
ASSESSMENT_RBAC_ENFORCED = os.getenv('ASSESSMENT_RBAC_ENFORCED', 'False').lower() in ('true', '1', 't')

TRANSFORMATION_RENDERER = os.getenv('TRANSFORMATION_RENDERER', 'morph').strip().lower()
TRANSFORMATION_AI_ENABLED = os.getenv('TRANSFORMATION_AI_ENABLED', 'True').lower() in ('true', '1', 't')
TRANSFORMATION_AI_MAX_RETRIES = max(0, int(os.getenv('TRANSFORMATION_AI_MAX_RETRIES', '2')))
TRANSFORMATION_AI_MILESTONES = max(1, min(3, int(os.getenv('TRANSFORMATION_AI_MILESTONES', '3'))))
TRANSFORMATION_AI_CONCURRENCY = max(1, min(3, int(os.getenv('TRANSFORMATION_AI_CONCURRENCY', '3'))))
TRANSFORMATION_MAX_COST_USD_PER_ASSESSMENT = float(os.getenv('TRANSFORMATION_MAX_COST_USD_PER_ASSESSMENT', '0.25'))
TRANSFORMATION_PROMPT_VERSION = os.getenv('TRANSFORMATION_PROMPT_VERSION', 'v4').strip()
REPLICATE_API_TOKEN = os.getenv('REPLICATE_API_TOKEN', '').strip()
REPLICATE_TRANSFORMATION_MODEL = os.getenv('REPLICATE_TRANSFORMATION_MODEL', 'black-forest-labs/flux-kontext-dev').strip()
REPLICATE_SECONDARY_MODEL = os.getenv('REPLICATE_SECONDARY_MODEL', '').strip()
REPLICATE_TRANSFORMATION_COST_USD = float(os.getenv('REPLICATE_TRANSFORMATION_COST_USD', '0.04'))
REPLICATE_TIMEOUT_SECONDS = int(os.getenv('REPLICATE_TIMEOUT_SECONDS', '180'))
REPLICATE_FLUX_GUIDANCE = float(os.getenv('REPLICATE_FLUX_GUIDANCE', '3.0'))
REPLICATE_FLUX_STEPS = int(os.getenv('REPLICATE_FLUX_STEPS', '35'))
REPLICATE_FLUX_OUTPUT_FORMAT = os.getenv('REPLICATE_FLUX_OUTPUT_FORMAT', 'webp').strip().lower()
REPLICATE_FLUX_OUTPUT_QUALITY = int(os.getenv('REPLICATE_FLUX_OUTPUT_QUALITY', '95'))

FAL_TRANSFORMATION_MODEL = os.getenv('FAL_TRANSFORMATION_MODEL', 'fal-ai/flux-2/flash/edit').strip()
FAL_TRANSFORMATION_COST_USD = float(os.getenv('FAL_TRANSFORMATION_COST_USD', '0.005'))

FAL_KEY = os.getenv('FAL_KEY', '').strip()
FAL_BODY_SCAN_MODEL = os.getenv('FAL_BODY_SCAN_MODEL', 'fal-ai/sam-3/3d-body').strip()
FAL_BODY_SCAN_TIMEOUT_SECONDS = int(os.getenv('FAL_BODY_SCAN_TIMEOUT_SECONDS', '180'))
BODY_SCAN_ENABLED = os.getenv('BODY_SCAN_ENABLED', 'True').lower() in ('true', '1', 't')

# ---------------------------------------------------------------------------
# Internationalization
# ---------------------------------------------------------------------------
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# ---------------------------------------------------------------------------
# Django REST Framework
# ---------------------------------------------------------------------------
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'apps.authentication.backends.PlatformJWTAuthentication',
        'apps.authentication.backends.TenantJWTAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 50,
    'EXCEPTION_HANDLER': 'rest_framework.views.exception_handler',
    # ---------------------------------------------------------------------------
    # DRF Throttle rates — Redis-independent per-IP fallback rate limiting.
    # Applied by apps/authentication/throttles.py on login, MFA, and refresh views.
    # These values can be overridden via environment variables; see settings below.
    # ---------------------------------------------------------------------------
    # SEC-10 FIX: Apply global throttle classes so every API endpoint has a rate
    # limit fallback. Auth endpoints use custom throttle classes declared in their
    # view; these catch everything else.
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.UserRateThrottle',
        'rest_framework.throttling.AnonRateThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'auth_login':   os.getenv('THROTTLE_RATE_LOGIN',   '10/minute'),
        'auth_mfa':     os.getenv('THROTTLE_RATE_MFA',     '5/minute'),
        'auth_refresh': os.getenv('THROTTLE_RATE_REFRESH', '20/minute'),
        # Wellness AI vision rate limit (per authenticated member)
        'wellness_ai_vision': os.getenv('THROTTLE_RATE_WELLNESS_AI_VISION', '10/minute'),
        # Vobiz Dial callbackUrl events (log-only webhook, several events per call leg)
        'telephony_dial_events': os.getenv('THROTTLE_RATE_TELEPHONY_DIAL_EVENTS', '600/minute'),
        # General API throttles (authenticated vs anonymous)
        'user': os.getenv('THROTTLE_RATE_API_USER', '1000/minute'),
        'anon': os.getenv('THROTTLE_RATE_API_ANON', '60/minute'),
    },
}


# ---------------------------------------------------------------------------
# SimpleJWT
# ---------------------------------------------------------------------------
JWT_ACCESS_MINUTES = int(os.getenv('JWT_ACCESS_TOKEN_LIFETIME_MINUTES', str(24 * 60)))  # Default 24 hours (1440 minutes)
JWT_REFRESH_DAYS = int(os.getenv('JWT_REFRESH_TOKEN_LIFETIME_DAYS', '7'))

# Refresh-token rotation. When ON, every refresh swaps the refresh token and blacklists the old
# one — but that causes spurious 401 -> forced re-logins whenever a client presents the previous
# token (parallel tabs, mobile+web on one account, or a rotated cookie that didn't persist). We
# default it OFF so the refresh token stays valid for its full lifetime; explicit logout still
# blacklists it, and is_token_revoked() still allows global session revocation. Re-enable with
# JWT_ROTATE_REFRESH_TOKENS=true only once the client reliably persists the rotated token.
JWT_ROTATE_REFRESH = os.getenv('JWT_ROTATE_REFRESH_TOKENS', 'false').lower() in ('true', '1', 't', 'yes')

SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=JWT_ACCESS_MINUTES),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=JWT_REFRESH_DAYS),
    'ROTATE_REFRESH_TOKENS': JWT_ROTATE_REFRESH,
    'BLACKLIST_AFTER_ROTATION': JWT_ROTATE_REFRESH,
    'UPDATE_LAST_LOGIN': True,
    'ALGORITHM': 'HS256',
    'SIGNING_KEY': SECRET_KEY,
    'VERIFYING_KEY': None,
    'AUTH_HEADER_TYPES': ('Bearer',),
    'USER_ID_FIELD': 'id',
    'USER_ID_CLAIM': 'sub',
    'TOKEN_TYPE_CLAIM': 'token_type',
    'JTI_CLAIM': 'jti',
}

# ---------------------------------------------------------------------------
# CORS — Whitelist explicitly; allow all localhost ports in DEBUG
# ---------------------------------------------------------------------------
CORS_ALLOW_ALL_ORIGINS = False
CORS_ALLOW_CREDENTIALS = True

# Read allowed origins from env — comma-separated list
_cors_origins_env = os.getenv(
    'CORS_ALLOWED_ORIGINS',
    (
        'http://localhost:5173,http://127.0.0.1:5173,'
        'http://localhost:5174,http://127.0.0.1:5174,'
        'http://localhost:5175,http://127.0.0.1:5175,'
        'http://localhost:3000,http://127.0.0.1:3000'
    ) if DEBUG else ''
)
CORS_ALLOWED_ORIGINS = [
    o.strip() for o in _cors_origins_env.split(',') if o.strip()
]
PROD_DOMAINS = [
    'https://crm.sweatfitwellness.com',
    'https://sweatfitwellness.com',
    'https://api.sweatfitwellness.com',
]
for origin in PROD_DOMAINS:
    if origin not in CORS_ALLOWED_ORIGINS:
        CORS_ALLOWED_ORIGINS.append(origin)

if DEBUG:
    CORS_ALLOWED_ORIGIN_REGEXES = [
        r"^http://(localhost|127\.0\.0\.1)(:\d+)?$",
        r"^http://(192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|172\.(1[6-9]|2\d|3[01])\.\d+\.\d+)(:\d+)?$",
    ]

from corsheaders.defaults import default_headers

CORS_ALLOW_HEADERS = list(default_headers) + [
    'x-tenant-slug',
    'x-correlation-id',
    'x-idempotency-key',
    'idempotency-key',
    'x-tenant-id',
    'x-voice-agent-token',
]

if not CORS_ALLOWED_ORIGINS and not DEBUG:
    import warnings
    warnings.warn(
        'WARNING: CORS_ALLOWED_ORIGINS is empty in production. '
        'Frontend requests will be blocked by CORS. Set CORS_ALLOWED_ORIGINS in .env.',
        stacklevel=2,
    )

# CSRF trusted origins — read from env, with dev fallback
_csrf_origins_env = os.getenv(
    'CSRF_TRUSTED_ORIGINS',
    (
        'http://localhost:5173,http://localhost:5174,http://localhost:5175,http://localhost:3000,'
        'http://127.0.0.1:5173,http://127.0.0.1:5174,http://127.0.0.1:5175,http://127.0.0.1:3000'
    ) if DEBUG else ''
)
CSRF_TRUSTED_ORIGINS = [
    o.strip() for o in _csrf_origins_env.split(',') if o.strip()
]
for origin in PROD_DOMAINS:
    if origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(origin)

# ---------------------------------------------------------------------------
# Security hardening — applied in non-DEBUG environments
# ---------------------------------------------------------------------------
if not DEBUG:
    SECURE_BROWSER_XSS_FILTER = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    X_FRAME_OPTIONS = 'DENY'
    SECURE_HSTS_SECONDS = int(os.getenv('SECURE_HSTS_SECONDS', '31536000'))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True

# ---------------------------------------------------------------------------
# drf-spectacular
# ---------------------------------------------------------------------------
SPECTACULAR_SETTINGS = {
    'TITLE': 'PerformanceOS API',
    'DESCRIPTION': 'Multi-tenant Fitness SaaS Platform — Phase 1 Layer 1 Foundation',
    'VERSION': '2.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
    'COMPONENT_SPLIT_REQUEST': True,
    'SECURITY': [{'jwtAuth': []}],
    'APPEND_COMPONENTS': {
        'securitySchemes': {
            'jwtAuth': {
                'type': 'http',
                'scheme': 'bearer',
                'bearerFormat': 'JWT',
            }
        }
    },
}

# ---------------------------------------------------------------------------
# Tenant DB Settings
# ---------------------------------------------------------------------------
# Prefix for dynamically-provisioned tenant database names
TENANT_DB_PREFIX = os.getenv('TENANT_DB_PREFIX', 'tenant_')
# Template database used as base for new tenant DB provisioning
TENANT_DB_TEMPLATE = os.getenv('TENANT_DB_TEMPLATE', 'template1')
# PostgreSQL superuser credentials for provisioning new tenant databases
TENANT_PROVISION_DB_USER = os.getenv('PROVISION_DB_USER', _parsed.username or 'postgres')
TENANT_PROVISION_DB_PASSWORD = os.getenv('PROVISION_DB_PASSWORD', str(_parsed.password or ''))
TENANT_PROVISION_DB_HOST = os.getenv('PROVISION_DB_HOST', _parsed.hostname or 'localhost')
TENANT_PROVISION_DB_PORT = int(os.getenv('PROVISION_DB_PORT', str(_parsed.port or 5432)))

# ---------------------------------------------------------------------------
# Structured Logging & Rotating File Handler
# ---------------------------------------------------------------------------
LOG_DIR = os.getenv('LOG_DIR', str(BASE_DIR / 'logs'))
ENABLE_FILE_LOGGING = os.getenv('ENABLE_FILE_LOGGING', 'true').lower() in ('true', '1', 'yes')
LOG_MAX_BYTES = int(os.getenv('LOG_MAX_BYTES', str(10 * 1024 * 1024)))  # 10 MB default
LOG_BACKUP_COUNT = int(os.getenv('LOG_BACKUP_COUNT', '5'))  # 5 rotations = 50 MB max per log file

_file_logging_available = False
if ENABLE_FILE_LOGGING:
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        _test_file = os.path.join(LOG_DIR, '.write_test')
        with open(_test_file, 'w') as _f:
            _f.write('ok')
        os.remove(_test_file)
        _file_logging_available = True
    except (OSError, PermissionError):
        _file_logging_available = False

_base_handlers = ['console']
if _file_logging_available:
    _base_handlers.append('file_app')

import logging

class CorrelationIdFilter(logging.Filter):
    def filter(self, record):
        if not hasattr(record, 'correlation_id'):
            record.correlation_id = '-'
        return True


LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {
        'correlation_id_filter': {
            '()': CorrelationIdFilter,
        },
    },
    'formatters': {
        'structured': {
            'format': '[{asctime}] {levelname} {name} | request={correlation_id} | {message}',
            'style': '{',
            'datefmt': '%Y-%m-%dT%H:%M:%S',
            'defaults': {'correlation_id': '-'},
        },
        'simple': {
            'format': '[{asctime}] {levelname} {name}: {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'simple',
        },
    },
    'root': {
        'handlers': _base_handlers,
        'level': os.getenv('LOG_LEVEL', 'DEBUG' if DEBUG else 'INFO'),
    },
    'loggers': {
        'django': {
            'handlers': _base_handlers,
            'level': os.getenv('DJANGO_LOG_LEVEL', 'INFO'),
            'propagate': False,
        },
        'django.db.backends': {
            'handlers': ['console'],
            'level': 'WARNING',  # Only log slow/error queries
            'propagate': False,
        },
        'apps': {
            'handlers': _base_handlers,
            'level': os.getenv('APP_LOG_LEVEL', 'DEBUG' if DEBUG else 'INFO'),
            'propagate': False,
        },
        'apps.tenant_core.meta': {
            'handlers': ['console', 'file_meta'] if _file_logging_available else ['console'],
            'level': os.getenv('META_LOG_LEVEL', 'INFO'),
            'propagate': False,
        },
        'config': {
            'handlers': _base_handlers,
            'level': os.getenv('APP_LOG_LEVEL', 'DEBUG' if DEBUG else 'INFO'),
            'propagate': False,
        },
        'redis': {
            'handlers': _base_handlers,
            'level': 'INFO',
            'propagate': False,
        },
    },
}

try:
    import concurrent_log_handler  # noqa: F401
    _ROTATING_HANDLER_CLASS = 'concurrent_log_handler.ConcurrentRotatingFileHandler'
except ImportError:
    _ROTATING_HANDLER_CLASS = 'logging.handlers.RotatingFileHandler'

if _file_logging_available:
    LOGGING['handlers']['file_app'] = {
        'class': _ROTATING_HANDLER_CLASS,
        'filename': os.path.join(LOG_DIR, 'application.log'),
        'maxBytes': LOG_MAX_BYTES,
        'backupCount': LOG_BACKUP_COUNT,
        'formatter': 'structured',
        'filters': ['correlation_id_filter'],
        'encoding': 'utf-8',
    }
    LOGGING['handlers']['file_meta'] = {
        'class': _ROTATING_HANDLER_CLASS,
        'filename': os.path.join(LOG_DIR, 'meta_integration.log'),
        'maxBytes': LOG_MAX_BYTES,
        'backupCount': LOG_BACKUP_COUNT,
        'formatter': 'structured',
        'filters': ['correlation_id_filter'],
        'encoding': 'utf-8',
    }

# ---------------------------------------------------------------------------
# Celery & Redis — Asynchronous Job Infrastructure (Sprint 7)
# ---------------------------------------------------------------------------
REDIS_URL = os.getenv('REDIS_URL', 'redis://localhost:6379/0')
CELERY_BROKER_URL = os.getenv('CELERY_BROKER_URL', REDIS_URL)
CELERY_RESULT_BACKEND = os.getenv('CELERY_RESULT_BACKEND', 'redis://localhost:6379/1')

# JSON-only task and result serialization (security hardening)
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = TIME_ZONE
CELERY_ENABLE_UTC = True

# Task execution and result expiry
CELERY_RESULT_EXPIRES = int(os.getenv('CELERY_RESULT_EXPIRES', '86400'))  # 24 hours
CELERY_TASK_TIME_LIMIT = int(os.getenv('CELERY_TASK_TIME_LIMIT', '600'))  # 10 minutes hard limit
CELERY_TASK_SOFT_TIME_LIMIT = int(os.getenv('CELERY_TASK_SOFT_TIME_LIMIT', '540'))  # 9 minutes soft limit
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True

# Task queues
CELERY_TASK_DEFAULT_QUEUE = 'default'

# Tenant Migration Concurrency Limit (bounded aggregate parallelism across all Celery workers)
TENANT_MIGRATION_CONCURRENCY_LIMIT = int(os.getenv('TENANT_MIGRATION_CONCURRENCY_LIMIT', '4'))

# STRICT EAGER MODE RULE:
# Eager mode MUST be enabled ONLY when 'test' in sys.argv.
# In normal development and production, real Redis is used.
# If Redis is unavailable outside test mode, Celery will raise an OperationalError (fail fast).
if 'test' in sys.argv:
    CELERY_TASK_ALWAYS_EAGER = True
    CELERY_TASK_EAGER_PROPAGATES = True
    # Throttle rates must be permissive in tests: all 352 tests run from the same
    # loopback IP in-process, sharing the LocMemCache throttle counter.  Without this
    # override, sequential login tests trip the 10/min limit and return 429 instead of
    # the expected status code.  This mirrors the CELERY_TASK_ALWAYS_EAGER pattern.
    REST_FRAMEWORK['DEFAULT_THROTTLE_RATES'] = {
        'auth_login':   '10000/minute',
        'auth_mfa':     '10000/minute',
        'auth_refresh': '10000/minute',
        'wellness_ai_vision': '10000/minute',
        'telephony_dial_events': '10000/minute',
        # Disable global API throttles in tests: all test requests share the same loopback IP.
        'user': '10000/minute',
        'anon': '10000/minute',
    }
    # Disable calling-hours gate in tests: tests run at arbitrary times and must not depend
    # on the current IST clock. Real enforcement is validated by unit tests that mock timezone.now().
    VOICE_CALLING_ENFORCE_HOURS = False
else:
    CELERY_TASK_ALWAYS_EAGER = False
    CELERY_TASK_EAGER_PROPAGATES = False

# Periodic task schedule (Celery Beat)
from celery.schedules import crontab  # noqa: E402

CELERY_BEAT_SCHEDULE = {
    'master-collect-resource-usage': {
        'task': 'apps.master.tasks.sync_all_tenant_resource_usage_async',
        'schedule': float(os.getenv('CELERY_SCHEDULE_USAGE_SECONDS', '600.0')),  # every 10 min
    },
    'master-check-database-health': {
        'task': 'apps.master.tasks.check_all_tenant_databases_health_async',
        'schedule': float(os.getenv('CELERY_SCHEDULE_HEALTH_SECONDS', '300.0')),  # every 5 min
    },
    'master-sync-product-catalog': {
        'task': 'apps.master.tasks.sync_tenant_catalogs_async',
        'schedule': float(os.getenv('CELERY_SCHEDULE_CATALOG_SECONDS', '86400.0')),  # daily
    },
    'master-renew-due-subscriptions': {
        'task': 'apps.master.tasks.renew_due_subscriptions_async',
        'schedule': float(os.getenv('CELERY_SCHEDULE_RENEWALS_SECONDS', '3600.0')),  # hourly
    },
    'master-generate-rolling-occurrences': {
        'task': 'apps.master.tasks.generate_all_tenants_rolling_occurrences_async',
        'schedule': float(os.getenv('CELERY_SCHEDULE_OCCURRENCES_SECONDS', '86400.0')),  # daily rolling 30-day horizon
    },
    'tenant-recover-unprocessed-meta-imports': {
        'task': 'apps.tenant_core.tasks_meta_leads.recover_meta_imports_periodic_task',
        'schedule': float(os.getenv('CELERY_SCHEDULE_META_RECOVERY_SECONDS', '120.0')),  # every 2 min
    },
    'tenant-reconcile-meta-leads': {
        'task': 'apps.tenant_core.tasks_meta_leads.reconcile_meta_leads_task',
        'schedule': float(os.getenv('CELERY_SCHEDULE_META_RECONCILE_SECONDS', '21600.0')),  # every 6 hours
    },
    'master-process-booking-auto-cancellations': {
        'task': 'apps.master.tasks.process_all_tenants_booking_auto_cancellations_async',
        'schedule': float(os.getenv('CELERY_SCHEDULE_BOOKING_AUTOCANCEL_SECONDS', '120.0')),  # every 2 min
    },
    'tenant-process-trial-voice-reminders': {
        'task': 'apps.tenant_core.tasks_voice_calling.process_trial_voice_reminders_task',
        'schedule': float(os.getenv('CELERY_SCHEDULE_VOICE_REMINDERS_SECONDS', '1800.0')),  # every 30 min
    },
    'tenant-reconcile-pending-payments': {
        'task': 'apps.tenant_core.tasks.reconcile_pending_payment_orders_periodic_task',
        'schedule': float(os.getenv('CELERY_SCHEDULE_RZP_RECONCILE_SECONDS', '600.0')),  # every 10 min
    },
    'tenant-reassign-inactive-owner-leads': {
        'task': 'apps.tenant_core.tasks.reassign_inactive_owner_leads_task',
        'schedule': float(os.getenv('CELERY_SCHEDULE_INACTIVE_OWNER_LEADS_SECONDS', '3600.0')),  # hourly safety sweep
    },
    'tenant-expire-overdue-memberships': {
        'task': 'apps.tenant_core.tasks.expire_overdue_memberships_periodic_task',
        'schedule': float(os.getenv('CELERY_SCHEDULE_MEMBERSHIP_EXPIRY_SECONDS', '3600.0')),  # hourly
    },
    'tenant-gate-health': {
        'task': 'apps.tenant_core.tasks.gate_health_periodic_task',
        'schedule': float(os.getenv('CELERY_SCHEDULE_GATE_HEALTH_SECONDS', '120.0')),
    },
    'tenant-timewatch-sync-punches': {
        'task': 'apps.tenant_core.tasks.timewatch_sync_punches_periodic_task',
        'schedule': float(os.getenv('CELERY_SCHEDULE_TIMEWATCH_SYNC_SECONDS', '60.0')),  # every minute: gate check-in -> attendance
        'options': {'expires': 55},
    },
    'tenant-membership-expiry-reminders': {
        'task': 'apps.tenant_core.tasks.send_membership_expiry_reminders_periodic_task',
        'schedule': float(os.getenv('CELERY_SCHEDULE_MEMBERSHIP_REMINDER_SECONDS', '86400.0')),  # daily
    },
    'tenant-trial-followthrough': {
        'task': 'apps.tenant_core.tasks.trial_followthrough_periodic_task',
        'schedule': float(os.getenv('CELERY_SCHEDULE_TRIAL_FOLLOWTHROUGH_SECONDS', '3600.0')),  # hourly: 8pm reminder + next-day close-out
    },
    'tenant-member-lead-merge': {
        'task': 'apps.tenant_core.tasks.member_lead_merge_nightly_task',
        'schedule': crontab(hour=21, minute=30),  # 03:00 IST: one lead record per member
    },
}



# ---------------------------------------------------------------------------
# Zata.ai S3-Compatible Private Object Storage (Sprint 7)
# ---------------------------------------------------------------------------
ZATA_S3_ENDPOINT_URL = os.getenv('ZATA_S3_ENDPOINT_URL', 'https://s3.zata.ai')
ZATA_S3_ACCESS_KEY_ID = os.getenv('ZATA_S3_ACCESS_KEY_ID', '')
ZATA_S3_SECRET_ACCESS_KEY = os.getenv('ZATA_S3_SECRET_ACCESS_KEY', '')
ZATA_S3_BUCKET_NAME = os.getenv('ZATA_S3_BUCKET_NAME', 'fitness-platform-private')
ZATA_S3_REGION_NAME = os.getenv('ZATA_S3_REGION_NAME', 'us-east-1')
ZATA_S3_USE_SSL = True  # Strictly require HTTPS/TLS transport

# Expiry settings (in seconds)
ZATA_S3_UPLOAD_EXPIRES = int(os.getenv('ZATA_S3_UPLOAD_EXPIRES', '900'))    # 15 minutes TTL for presigned PUT
ZATA_S3_DOWNLOAD_EXPIRES = int(os.getenv('ZATA_S3_DOWNLOAD_EXPIRES', '3600'))  # 60 minutes TTL for presigned GET
ZATA_S3_MAX_FILE_SIZE = int(os.getenv('ZATA_S3_MAX_FILE_SIZE', str(50 * 1024 * 1024)))  # 50 MB max



# ---------------------------------------------------------------------------
# Meta Lead Ads Integration & Outbound Safety (Development Simulator)
# ---------------------------------------------------------------------------
DEPLOYMENT_ENVIRONMENT = os.getenv('DEPLOYMENT_ENVIRONMENT', 'development' if DEBUG else 'production').lower()
META_LEAD_SIMULATOR_ENABLED = os.getenv('META_LEAD_SIMULATOR_ENABLED', 'true' if DEBUG else 'false').lower() in ('true', '1', 't')
COMMUNICATIONS_OUTBOUND_ENABLED = os.getenv('COMMUNICATIONS_OUTBOUND_ENABLED', 'false' if DEBUG else 'true').lower() in ('true', '1', 't')
WHATSAPP_SANDBOX_MODE = os.getenv('WHATSAPP_SANDBOX_MODE', 'true' if DEBUG else 'false').lower() in ('true', '1', 't')
VOICE_CALLING_ENABLED = os.getenv('VOICE_CALLING_ENABLED', 'false').lower() in ('true', '1', 't', 'yes')
# Calling hours enforcement (IST / Asia/Kolkata). Calls outside the window are rejected.
# VOICE_CALLING_ENFORCE_HOURS=false disables the check in staging/dev without changing production.
VOICE_CALLING_ENFORCE_HOURS = os.getenv('VOICE_CALLING_ENFORCE_HOURS', 'false' if DEBUG else 'true').lower() in ('true', '1', 't', 'yes')
VOICE_CALLING_HOURS_START = int(os.getenv('VOICE_CALLING_HOURS_START', '9'))   # 09:00 IST
VOICE_CALLING_HOURS_END   = int(os.getenv('VOICE_CALLING_HOURS_END',   '21'))  # 21:00 IST
# Telephony routing: an agent is routable only if their browser sent a presence heartbeat this
# recently. The WebPhone heartbeat is every 45 s, so 120 s tolerates two missed beats.
TELEPHONY_BROWSER_LIVENESS_SECONDS = int(os.getenv('TELEPHONY_BROWSER_LIVENESS_SECONDS', '120'))
# Inbound overflow: number of overflow rings AFTER the primary agent's ring.
# 3 means the primary rep plus up to 3 overflow reps (4 reps in total), then the call is closed.
TELEPHONY_MAX_OVERFLOW_ATTEMPTS_AFTER_PRIMARY = int(
    os.getenv('TELEPHONY_MAX_OVERFLOW_ATTEMPTS_AFTER_PRIMARY', '3')
)
# Longest call a presence heartbeat will treat as still live. Past this, an open session no longer keeps
# an agent ON_CALL: with no sweeper, a lost hangup webhook would otherwise strand the agent forever.
TELEPHONY_MAX_CALL_DURATION_MINUTES = int(os.getenv('TELEPHONY_MAX_CALL_DURATION_MINUTES', '120'))
# Temporary, for the heartbeat-cadence experiment: log the writer (user and tab) of each heartbeat.
TELEPHONY_HEARTBEAT_TRACE = os.getenv('TELEPHONY_HEARTBEAT_TRACE', 'false').lower() in ('true', '1', 'yes')
META_APP_ID = os.getenv('META_APP_ID', '').strip()
META_APP_SECRET = os.getenv('META_APP_SECRET', '').strip()
META_WEBHOOK_VERIFY_TOKEN = os.getenv('META_WEBHOOK_VERIFY_TOKEN', '').strip()
META_TOKEN_ENCRYPTION_KEY = os.getenv('META_TOKEN_ENCRYPTION_KEY', '').strip()
# NOTE: BACKEND_PUBLIC_URL and META_REDIRECT_URI are defined at line ~220 above
# with smart environment-aware defaults. Do NOT redefine them here.
GUPSHUP_API_KEY = os.getenv('GUPSHUP_API_KEY', 'sk_e6941c4bab9947adaf787a47f17577aa').strip()
GUPSHUP_APP_NAME = os.getenv('GUPSHUP_APP_NAME', 'SweatFit').strip()
GUPSHUP_SOURCE_NUMBER = os.getenv('GUPSHUP_SOURCE_NUMBER', '917834811114').strip()



# ---------------------------------------------------------------------------
# Razorpay Payment Gateway (Test Mode / Production)
# ---------------------------------------------------------------------------
RAZORPAY_KEY_ID = os.getenv('RAZORPAY_KEY_ID', '').strip()
RAZORPAY_KEY_SECRET = os.getenv('RAZORPAY_KEY_SECRET', '').strip()
RAZORPAY_WEBHOOK_SECRET = os.getenv('RAZORPAY_WEBHOOK_SECRET', '').strip()


# ---------------------------------------------------------------------------
# Email / SMTP Configuration
# Reads Gmail SMTP values + App Password from .env.
# EMAIL_USE_TLS and EMAIL_USE_SSL are parsed as booleans.
# ---------------------------------------------------------------------------
EMAIL_BACKEND = os.getenv('EMAIL_BACKEND', 'django.core.mail.backends.smtp.EmailBackend').strip()
EMAIL_HOST = os.getenv('EMAIL_HOST', 'smtp.gmail.com').strip()
EMAIL_PORT = int(os.getenv('EMAIL_PORT', '587'))
EMAIL_USE_TLS = os.getenv('EMAIL_USE_TLS', 'True').strip().lower() in ('true', '1', 't', 'yes')
EMAIL_USE_SSL = os.getenv('EMAIL_USE_SSL', 'False').strip().lower() in ('true', '1', 't', 'yes')
EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER', '').strip()
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD', '').strip()
DEFAULT_FROM_EMAIL = os.getenv('DEFAULT_FROM_EMAIL', EMAIL_HOST_USER).strip()
SERVER_EMAIL = DEFAULT_FROM_EMAIL

# ---------------------------------------------------------------------------
# Sentry Error Monitoring & Alerting (Production / Staging)
# ---------------------------------------------------------------------------
SENTRY_DSN = os.getenv('SENTRY_DSN', '').strip()
if SENTRY_DSN:
    try:
        import sentry_sdk
        from sentry_sdk.integrations.django import DjangoIntegration
        from sentry_sdk.integrations.celery import CeleryIntegration

        sentry_sdk.init(
            dsn=SENTRY_DSN,
            integrations=[DjangoIntegration(), CeleryIntegration()],
            traces_sample_rate=float(os.getenv('SENTRY_TRACES_SAMPLE_RATE', '0.1')),
            send_default_pii=False,
            environment=os.getenv('ENVIRONMENT', 'production' if not DEBUG else 'development'),
        )
    except ImportError:
        pass


# ---------------------------------------------------------------------------
# AI Vision Services (Google Gemini 1.5 Flash Vision - Free Tier)
# ---------------------------------------------------------------------------
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY', '').strip()

# ---------------------------------------------------------------------------
# Static and Media File Storage
# ---------------------------------------------------------------------------
STATIC_URL = '/static/'
STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')
MEDIA_URL = '/media/'
MEDIA_ROOT = os.path.join(BASE_DIR, 'media')



# Branch fallback trainer logins: see and run attendance for ALL classes of their branch,
# whether or not they are assigned (cover when the assigned trainer is absent or their login fails).
BRANCH_FALLBACK_TRAINER_CODES = {
    'TRN-DC95F0': '033b5c3c-0477-4b98-a473-0dd91fdf1bfe',  # Trainer Andheri -> Sweat Andheri West
    'TRN-2F839C': 'e6a23bd5-cdf7-4fd9-a921-9bc848db4052',  # Trainer Goregoan -> Sweat Goregaon West
    'TRN-94D5C2': 'cf447d73-a91b-4c0c-95d4-9fcf4844363c',  # Trainer Malad -> Sweat Malad West
}
