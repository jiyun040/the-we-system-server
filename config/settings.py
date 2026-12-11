import os
from pathlib import Path

# PyMySQL is a pure-Python MySQL driver and works on local macOS development
# machines without the native mysqlclient build toolchain.
try:
    import pymysql
except ImportError:
    pymysql = None
else:
    pymysql.install_as_MySQLdb()

from django.core.exceptions import ImproperlyConfigured


BASE_DIR = Path(__file__).resolve().parent.parent


def load_local_env():
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


load_local_env()


def env_bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def env_list(name: str, default: str = "") -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ImproperlyConfigured(f"{name} 환경변수가 필요합니다.")
    return value


SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "local-development-only-secret-key")
DEBUG = env_bool("DJANGO_DEBUG", True)
ALLOWED_HOSTS = env_list(
    "DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,0.0.0.0,testserver"
)

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "core",
]

MIDDLEWARE = [
    "core.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Bootstrap can contain document bodies and attachment metadata. Compress
    # large JSON responses before sending them to Flutter clients.
    "django.middleware.gzip.GZipMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    }
]
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DB_ENGINE = os.getenv("DB_ENGINE", "sqlite").strip().lower()

if DB_ENGINE == "mysql":
    mysql_options = {
        "charset": "utf8mb4",
        "init_command": "SET sql_mode='STRICT_TRANS_TABLES'",
    }
    db_ssl_ca = os.getenv("DB_SSL_CA", "").strip()
    if db_ssl_ca:
        mysql_options["ssl"] = {"ca": db_ssl_ca}

    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.mysql",
            "NAME": required_env("DB_NAME"),
            "USER": required_env("DB_USER"),
            "PASSWORD": required_env("DB_PASSWORD"),
            "HOST": required_env("DB_HOST"),
            "PORT": os.getenv("DB_PORT", "3306"),
            "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", "60")),
            "OPTIONS": mysql_options,
        }
    }
elif DB_ENGINE == "sqlite":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": Path(os.getenv("DATABASE_PATH", BASE_DIR / "db.sqlite3")),
            "OPTIONS": {"timeout": 30},
        }
    }
else:
    raise ImproperlyConfigured("DB_ENGINE은 sqlite 또는 mysql이어야 합니다.")

# PDAM is deliberately configured as a second *database* connection.  The ERP
# never calls a PDAM HTTP API.  PDAM_SALES_QUERY must be a read-only SELECT that
# returns the documented aliases: source_id, project_name, contractor, partner,
# elevator, start_date, end_date, status, category and optionally updated_at.
PDAM_SALES_QUERY = os.getenv("PDAM_SALES_QUERY", "").strip()
PDAM_DB_NAME = os.getenv("PDAM_DB_NAME", "").strip()
PDAM_DB_USER = os.getenv("PDAM_DB_USER", "").strip()
PDAM_DB_PASSWORD = os.getenv("PDAM_DB_PASSWORD", "")
PDAM_DB_HOST = os.getenv("PDAM_DB_HOST", "").strip()
PDAM_DB_PORT = int(os.getenv("PDAM_DB_PORT", "3306"))
if PDAM_DB_NAME:
    DATABASES["pdam"] = {
        "ENGINE": "django.db.backends.mysql",
        "NAME": PDAM_DB_NAME,
        "USER": PDAM_DB_USER,
        "PASSWORD": PDAM_DB_PASSWORD,
        "HOST": PDAM_DB_HOST,
        "PORT": PDAM_DB_PORT,
        "CONN_MAX_AGE": int(os.getenv("PDAM_DB_CONN_MAX_AGE", "60")),
        "OPTIONS": {"charset": "utf8mb4", "init_command": "SET sql_mode='STRICT_TRANS_TABLES'"},
    }

# 첫 번째 해셔로 새 비밀번호를 저장한다. 기존 PBKDF2 비밀번호도 계속 확인되며,
# 사용자가 다음에 로그인하면 Django가 자동으로 Argon2로 다시 저장한다.
PASSWORD_HASHERS = [
    "core.hashers.TheWeArgon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.BCryptSHA256PasswordHasher",
    "django.contrib.auth.hashers.ScryptPasswordHasher",
]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

AUTH_USER_MODEL = "core.User"
LANGUAGE_CODE = "ko-kr"
TIME_ZONE = "Asia/Seoul"
USE_I18N = True
USE_TZ = True
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"
# 로그인·권한 확인을 거쳐서만 내려주는 파일. nginx /media/로 공개하지 않는다.
PRIVATE_MEDIA_ROOT = Path(os.getenv("PRIVATE_MEDIA_ROOT", BASE_DIR / "private-media"))
# nginx internal location 경로(예: /_private-media/). 설정하면 큰 파일을 nginx가 직접 보낸다.
PRIVATE_MEDIA_ACCEL_REDIRECT = os.getenv("PRIVATE_MEDIA_ACCEL_REDIRECT", "")
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

CORS_ALLOWED_ORIGINS = env_list(
    "CORS_ALLOWED_ORIGINS",
    "http://localhost:3000,http://localhost:5173,http://localhost:8080",
)
CSRF_TRUSTED_ORIGINS = env_list("CSRF_TRUSTED_ORIGINS")
CORS_ALLOW_ALL_ORIGINS = DEBUG and env_bool("CORS_ALLOW_ALL_ORIGINS", False)
DEV_ALLOW_ANONYMOUS = DEBUG and env_bool("DEV_ALLOW_ANONYMOUS", True)
DEV_DEFAULT_USERNAME = os.getenv("DEV_DEFAULT_USERNAME", "edu_manager")
TOKEN_TTL_HOURS = int(os.getenv("TOKEN_TTL_HOURS", "168"))
DATA_UPLOAD_MAX_MEMORY_SIZE = int(os.getenv("DATA_UPLOAD_MAX_MEMORY_SIZE", str(20 * 1024 * 1024)))

if not DEBUG:
    if SECRET_KEY == "local-development-only-secret-key" or len(SECRET_KEY) < 32:
        raise ImproperlyConfigured("운영 환경에서는 32자 이상의 DJANGO_SECRET_KEY가 필요합니다.")
    SECURE_SSL_REDIRECT = env_bool("SECURE_SSL_REDIRECT", True)
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    USE_X_FORWARDED_HOST = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = int(os.getenv("SECURE_HSTS_SECONDS", "31536000"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = env_bool("SECURE_HSTS_PRELOAD", False)
