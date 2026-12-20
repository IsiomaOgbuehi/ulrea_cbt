from pydantic_settings import BaseSettings
from typing import Literal

from pydantic import ConfigDict


class Settings(BaseSettings):
    model_config = ConfigDict(env_file=".env", env_file_encoding="utf-8")

    ENVIRONMENT: str = "dev"

    # Database
    # Connections per process. During an exam every autosave and heartbeat needs
    # one briefly; keep pool_size + max_overflow (x replicas) under the
    # database's connection limit.
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 5
    # How long a request waits for a free connection before failing. Matches the
    # web app's 30s request timeout, so a short database slowdown makes saves
    # slower instead of failing them.
    DB_POOL_TIMEOUT: int = 30
    # Request limits (see core/security.py). Per minute; 0 turns a limit off.
    # Signed-in users: an exam page makes ~3-10 requests a minute.
    RATE_LIMIT_PER_USER_PER_MINUTE: int = 600
    # Anonymous requests per network address (a school shares one): high, against floods.
    RATE_LIMIT_PER_NETWORK_PER_MINUTE: int = 1200
    # Set the same value here and as PROXY_SHARED_SECRET in the web app: only
    # requests through the app's proxy are served. Unset: anyone may call the API.
    PROXY_SHARED_SECRET: str | None = None
        # Live exams on Redis (answers buffered then written in bulk, status and
    # questions cached). Off: every request goes straight to the database, as
    # before. Also falls back to the database on its own whenever Redis fails.
    LIVE_EXAM_REDIS: bool = True
    # How often buffered answers are written to the database (seconds).
    ANSWER_FLUSH_SECONDS: float = 2.0
    # Attempts allowed to start per second per exam; more wait their turn (429 +
    # Retry-After). The exam clock only starts once the questions load, so
    # waiting costs candidates no time. 0 = no limit.
    ATTEMPT_STARTS_PER_SECOND: int = 150
    DATABASE_URL: str = "" #  "postgresql://admin:admin@localhost:5432/item_bank" # 

    POSTGRES_SERVER: str | None = None
    POSTGRES_PORT: int | None = None
    POSTGRES_DB: str | None = None
    POSTGRES_USER: str | None = None
    POSTGRES_PASSWORD: str | None = None

    # Auth Secret Key
    SECRET_KEY: str
    JWT_SECRET: str
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    JWT_ALGORITHM: str
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    AUTH_SERVICE_URL: str = "http://localhost:9000"   # base URL; a trailing /api/v1 is tolerated
    INTERNAL_SECRET: str | None = None  # must match auth service


    OTP_SECRET: str
    
    # Redis
    REDIS_URL: str | None = None

    # ------------------------------------------------------------------
    # Uploaded media (images in question / option rich text)
    # See MEDIA_STORAGE.md. "local" = folder on this server, "spaces" = DO Spaces.
    # ------------------------------------------------------------------
    STORAGE_BACKEND: Literal["local", "spaces"] = "local"
    MEDIA_MAX_IMAGE_MB: int = 5
    # Public URL prefix embedded in question HTML. Prefer a domain you own
    # (https://media.example.com) so storage can change without breaking links.
    # Defaults: local -> http://localhost:8000{MEDIA_URL_PATH};
    #           spaces -> https://{SPACES_BUCKET}.{SPACES_REGION}.cdn.digitaloceanspaces.com
    MEDIA_PUBLIC_BASE_URL: str | None = None

    # The web app, for links back from payment pages (transcript fees).
    FRONTEND_URL: str = "http://localhost:8080"

    # local backend
    MEDIA_ROOT: str = "media"        # folder files are written to
    MEDIA_URL_PATH: str = "/media"   # where this app serves MEDIA_ROOT
    MEDIA_SERVE_LOCAL: bool = True   # set False when nginx serves MEDIA_ROOT instead

    # DigitalOcean Spaces backend
    SPACES_KEY: str | None = None
    SPACES_SECRET: str | None = None
    SPACES_BUCKET: str | None = None
    SPACES_REGION: str = "fra1"
    SPACES_ENDPOINT_URL: str | None = None  # default https://{SPACES_REGION}.digitaloceanspaces.com
    # REDIS_HOST: str = "localhost"
    # REDIS_PORT: int = 6379


settings = Settings()
