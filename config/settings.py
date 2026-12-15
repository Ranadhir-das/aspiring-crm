
import environ
from pathlib import Path

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env()

environ.Env.read_env(BASE_DIR / ".env", overwrite=True)

# Publish metadata only after verifying the matching, signed APK on the server.
# Empty defaults intentionally return 503 rather than advertise an unverified build.
CALLER_APP_UPDATE = {
    'latest_version': env('CALLER_APP_LATEST_VERSION', default=''),
    'version_code': env.int('CALLER_APP_VERSION_CODE', default=0),
    'minimum_version_code': env.int('CALLER_APP_MINIMUM_VERSION_CODE', default=1),
    'mandatory': env.bool('CALLER_APP_UPDATE_MANDATORY', default=False),
    'download_url': env('CALLER_APP_DOWNLOAD_URL', default='https://vaaniapp.co.in/dist/vaani.apk'),
    'release_notes': env.json('CALLER_APP_RELEASE_NOTES', default=[]),
}
# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/6.1/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = env("SECRET_KEY")

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = env.bool("DEBUG", default=False)

ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=[
    "localhost",
    "127.0.0.1",
    "testserver",
    "192.168.31.191"
])

CORS_ALLOWED_ORIGINS = env.list("WEBSITE_CORS_ALLOWED_ORIGINS", default=[
    "https://authenticattest.com",
    "https://www.authenticattest.com",
])

if not DEBUG:
    # Nginx terminates TLS and proxies plain HTTP to Gunicorn; without this,
    # Django thinks every request is insecure and rejects/loops on HTTPS checks.
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = env.bool("SECURE_SSL_REDIRECT", default=True)
    CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])

AUTH_USER_MODEL = "accounts.User"
# Application definition

INSTALLED_APPS = [
    'daphne',  # must precede staticfiles so its ASGI-aware runserver takes over

    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    "rest_framework",
    "rest_framework.authtoken",
    "corsheaders",
    "channels",

    "apps.accounts",
    "apps.notifications",
    "apps.leads",
    "apps.calls",
    "apps.followups",
    "apps.activity",
    "apps.web",
    "apps.chat",
    "apps.performance",
    "apps.messaging",
    "apps.quizzes",

]

ASGI_APPLICATION = 'config.asgi.application'

# In-memory channel layer works fine for local dev (single runserver process). Set
# REDIS_URL in production so multiple Daphne/worker processes share the same pub-sub.
REDIS_URL = env('REDIS_URL', default='')
CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels_redis.core.RedisChannelLayer',
        'CONFIG': {'hosts': [REDIS_URL]},
    } if REDIS_URL else {
        'BACKEND': 'channels.layers.InMemoryChannelLayer',
    }
}

# Public tile requests contain map coordinates; use an approved provider for your deployment.
EMPLOYEE_LOCATION_TILE_URL = env('EMPLOYEE_LOCATION_TILE_URL', default='https://tile.openstreetmap.org/{z}/{x}/{y}.png')
EMPLOYEE_LOCATION_TILE_ATTRIBUTION = env('EMPLOYEE_LOCATION_TILE_ATTRIBUTION', default='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors')
EMPLOYEE_LOCATION_STATUS_SECONDS = (
    env.int('EMPLOYEE_LOCATION_LIVE_SECONDS', default=30),
    env.int('EMPLOYEE_LOCATION_RECENT_SECONDS', default=300),
    env.int('EMPLOYEE_LOCATION_STALE_SECONDS', default=900),
)
EMPLOYEE_LOCATION_MAX_GAP_SECONDS = env.int('EMPLOYEE_LOCATION_MAX_GAP_SECONDS', default=300)
EMPLOYEE_LOCATION_MAX_ACCURACY_METERS = env.float('EMPLOYEE_LOCATION_MAX_ACCURACY_METERS', default=150)
EMPLOYEE_LOCATION_MAX_SPEED_MPS = env.float('EMPLOYEE_LOCATION_MAX_SPEED_MPS', default=55)

# Shared cache for rate-limiting (login, signup, location, public intake) and temporary tokens.
# In production with REDIS_URL, uses Redis with automatic in-process fallback to LocMemCache if Redis
# is restarting or unreachable. In local development or tests without REDIS_URL, uses LocMemCache directly.
CACHES = {
    'default': {
        'BACKEND': 'config.cache_backends.FallbackRedisCache',
        'LOCATION': REDIS_URL,
        'KEY_PREFIX': 'vaani',
        'TIMEOUT': 300,
        'OPTIONS': {
            'socket_connect_timeout': 2,
            'socket_timeout': 2,
            'retry_on_timeout': True,
        },
    } if REDIS_URL else {
        'BACKEND': 'config.cache_backends.AtomicLocMemCache',
        'LOCATION': 'vaani_locmem',
    },
}

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "apps.accounts.api.authentication.VerifiedSessionAuthentication",
    ],
    # Enforces trusted single-proxy header inspection behind Nginx to prevent
    # rate-limit bypass via spoofed X-Forwarded-For prefixes.
    "NUM_PROXIES": env.int("NUM_PROXIES", default=1),
    "DEFAULT_THROTTLE_RATES": {
        "desktop_registration": "5/min",
    },
}

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'apps.web.context_processors.notifications',
                'apps.web.context_processors.user_shift',
                'apps.web.context_processors.seo_context',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'


# Database
# https://docs.djangoproject.com/en/6.1/ref/settings/#databases

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("DB_NAME"),
        "USER": env("DB_USER"),
        "PASSWORD": env("DB_PASSWORD"),
        "HOST": env("DB_HOST"),
        "PORT": env("DB_PORT"),
    }
}


# Password validation
# https://docs.djangoproject.com/en/6.1/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/6.1/topics/i18n/

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'Asia/Kolkata'

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/6.1/howto/static-files/

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
MEDIA_URL = '/media/'
MEDIA_ROOT = Path(env('MEDIA_ROOT', default=str(BASE_DIR / 'media')))
try:
    MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
LOGIN_URL = 'web:login'
LOGIN_REDIRECT_URL = 'web:dashboard'
LOGOUT_REDIRECT_URL = 'web:login'


# Email
# https://docs.djangoproject.com/en/6.1/topics/email/#topic-email-configuration

MAILERS = {
    'default': {
        'BACKEND': 'django.core.mail.backends.console.EmailBackend',
    },
}

# Attendance JSON carries a bounded base64 camera image.
DATA_UPLOAD_MAX_MEMORY_SIZE = 5_000_000

FACE_MODEL_DIR = Path(env('FACE_MODEL_DIR', default=str(BASE_DIR / 'face_models')))
FACE_MATCH_THRESHOLD = env.float('FACE_MATCH_THRESHOLD', default=0.363)

# Global switch controlling office geofence & GPS quality enforcement for protected employee actions.
# Set to False via GPS_GEOFENCE_ENFORCEMENT_ENABLED=False in .env to temporarily allow logins/resumes
# without GPS or with degraded GPS signals. Defaults to True for security.
GPS_GEOFENCE_ENFORCEMENT_ENABLED = env.bool('GPS_GEOFENCE_ENFORCEMENT_ENABLED', default=True)

# Local dev default assumes caller-app is checked out as a sibling directory and built via
# scripts/build-android.ps1. Override with a real path once a signed release APK is hosted
# (see the deferred VPS deployment plan — this needs to move off local disk at deploy time).
CALLER_APK_PATH = Path(env('CALLER_APK_PATH', default=str(
    BASE_DIR.parent / 'caller-app' / 'android' / 'app' / 'build' / 'outputs' / 'apk' / 'debug' / 'app-debug.apk')))
CALLER_APK_METADATA_PATH = Path(env(
    'CALLER_APK_METADATA_PATH',
    default='/opt/vaani/app-download/latest.json',
))
DESKTOP_TRACKER_INSTALLER_PATH = Path(env(
    'DESKTOP_TRACKER_INSTALLER_PATH',
    default='/opt/vaani/app-download/VaaniTrackerSetup.exe',
))
DESKTOP_TRACKER_METADATA_PATH = Path(env(
    'DESKTOP_TRACKER_METADATA_PATH',
    default='/opt/vaani/app-download/desktop-latest.json',
))

# Discover isolated app tests and converted root tests, not manual database smoke scripts.
TEST_RUNNER = "config.test_runner.AppTestRunner"

# Independent website intake limits; existing authenticated API limits are unchanged.
PUBLIC_LEAD_BURST_RATE = env('PUBLIC_LEAD_BURST_RATE', default='5/min')
PUBLIC_LEAD_DAILY_RATE = env('PUBLIC_LEAD_DAILY_RATE', default='50/day')

# Website-claim outcomes only; batch/manual lead ownership is unchanged.
WEBSITE_LEAD_BUSY_RETRY_SECONDS = env.int('WEBSITE_LEAD_BUSY_RETRY_SECONDS', default=900)
WEBSITE_LEAD_NO_ANSWER_RETRY_SECONDS = env.int('WEBSITE_LEAD_NO_ANSWER_RETRY_SECONDS', default=3600)

# Website lead source authentication
WEBSITE_LEAD_REQUIRE_API_KEY = True
DEFAULT_WEBSITE_SOURCE_CODE = env('DEFAULT_WEBSITE_SOURCE_CODE', default='official_website')
DEFAULT_WEBSITE_SOURCE_NAME = env('DEFAULT_WEBSITE_SOURCE_NAME', default='Official Website')
DEFAULT_WEBSITE_API_KEY = env('DEFAULT_WEBSITE_API_KEY', default='')

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '[{asctime}] {levelname} [{name}] {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'loggers': {
        'apps.leads': {
            'handlers': ['console'],
            'level': env('LEADS_LOG_LEVEL', default='INFO'),
            'propagate': False,
        },
    },
}

# Explicit website origins; never use CORS as authentication.
from corsheaders.defaults import default_headers
CORS_ALLOW_HEADERS = (*default_headers, "x-api-key")

# Expo push credentials stay on the server.
WEBSITE_LEAD_PUSH_ENABLED = env.bool("WEBSITE_LEAD_PUSH_ENABLED", default=True)
EXPO_PUSH_ACCESS_TOKEN = env("EXPO_PUSH_ACCESS_TOKEN", default="")

# Smart Caller Workload Monitoring
CALLER_WORKLOAD_LOW_THRESHOLD = env.int("CALLER_WORKLOAD_LOW_THRESHOLD", default=10)
CALLER_WORKLOAD_TARGET_PENDING = env.int("CALLER_WORKLOAD_TARGET_PENDING", default=30)

# Call Recording AI Transcription (Hindi, English, Hinglish) & Summarization
AI_TRANSCRIBE_AUTO_ENABLED = env.bool("AI_TRANSCRIBE_AUTO_ENABLED", default=True)
AI_TRANSCRIBE_PROVIDER = env("AI_TRANSCRIBE_PROVIDER", default="auto")  # auto | gemini | groq | openai | local
AI_TRANSCRIBE_MIN_DURATION_SECONDS = env.int("AI_TRANSCRIBE_MIN_DURATION_SECONDS", default=5)
AI_LOCAL_WHISPER_MODEL = env("AI_LOCAL_WHISPER_MODEL", default="small")
AI_LOCAL_WHISPER_TASK = env("AI_LOCAL_WHISPER_TASK", default="translate")
AI_LOCAL_WHISPER_COMPUTE_TYPE = env("AI_LOCAL_WHISPER_COMPUTE_TYPE", default="int8")
AI_LOCAL_WHISPER_CPU_THREADS = env.int("AI_LOCAL_WHISPER_CPU_THREADS", default=2)
AI_LOCAL_WHISPER_DIR = Path(env("AI_LOCAL_WHISPER_DIR", default=str(BASE_DIR / "whisper_models")))
AI_LOCAL_MODEL_IDLE_SECONDS = env.int("AI_LOCAL_MODEL_IDLE_SECONDS", default=300)
AI_GEMINI_API_KEY = env("GEMINI_API_KEY", default="")
AI_GEMINI_MODEL = env("AI_GEMINI_MODEL", default="gemini-2.5-flash")
AI_GROQ_API_KEY = env("GROQ_API_KEY", default="")
AI_GROQ_WHISPER_MODEL = env("AI_GROQ_WHISPER_MODEL", default="whisper-large-v3-turbo")
AI_GROQ_LLM_MODEL = env("AI_GROQ_LLM_MODEL", default="llama-3.3-70b-versatile")
AI_OPENAI_API_KEY = env("OPENAI_API_KEY", default="")
AI_OPENAI_WHISPER_MODEL = env("AI_OPENAI_WHISPER_MODEL", default="whisper-1")
AI_OPENAI_LLM_MODEL = env("AI_OPENAI_LLM_MODEL", default="gpt-4o-mini")

# Omnichannel WhatsApp & Email Messaging Integration
PUBLIC_BASE_URL = env("PUBLIC_BASE_URL", default="http://localhost:8000")
WHATSAPP_PROVIDER = env("WHATSAPP_PROVIDER", default="sandbox")  # sandbox | meta_cloud | webhook_bsp | manual_handoff
WHATSAPP_API_VERSION = env("WHATSAPP_API_VERSION", default="v21.0")
WHATSAPP_PHONE_NUMBER_ID = env("WHATSAPP_PHONE_NUMBER_ID", default="")
WHATSAPP_BUSINESS_ACCOUNT_ID = env("WHATSAPP_BUSINESS_ACCOUNT_ID", default="")
WHATSAPP_ACCESS_TOKEN = env("WHATSAPP_ACCESS_TOKEN", default="")
WHATSAPP_APP_SECRET = env("WHATSAPP_APP_SECRET", default="")
WHATSAPP_WEBHOOK_VERIFY_TOKEN = env("WHATSAPP_WEBHOOK_VERIFY_TOKEN", default="vaani-whatsapp-verify")
WHATSAPP_BSP_WEBHOOK_URL = env("WHATSAPP_BSP_WEBHOOK_URL", default="")
WHATSAPP_BSP_API_KEY = env("WHATSAPP_BSP_API_KEY", default="")

MESSAGING_EMAIL_PROVIDER = env("MESSAGING_EMAIL_PROVIDER", default="sandbox")  # sandbox | smtp | resend | brevo
DEFAULT_FROM_NAME = env("DEFAULT_FROM_NAME", default="Vaani Admissions")
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="admissions@vaaniapp.co.in")
DEFAULT_REPLY_TO_EMAIL = env("DEFAULT_REPLY_TO_EMAIL", default="")
MESSAGING_SMTP_HOST = env("EMAIL_HOST", default="")
MESSAGING_SMTP_PORT = env.int("EMAIL_PORT", default=587)
MESSAGING_SMTP_USE_TLS = env.bool("EMAIL_USE_TLS", default=True)
MESSAGING_SMTP_USE_SSL = env.bool("EMAIL_USE_SSL", default=False)
MESSAGING_SMTP_USER = env("EMAIL_HOST_USER", default="")
MESSAGING_SMTP_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
RESEND_API_KEY = env("RESEND_API_KEY", default="")
BREVO_API_KEY = env("BREVO_API_KEY", default="")
