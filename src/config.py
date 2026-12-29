from typing import Literal
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    ENVIRONMENT: Literal["development", "production", "dev", "prod"] = "development"

    # Explicit direct URL overrides (if DATABASE_URL, REDIS_URL, or R2_ENDPOINT_URL are passed directly)
    EXPLICIT_DATABASE_URL: str | None = Field(
        default=None,
        validation_alias=AliasChoices("DATABASE_URL", "EXPLICIT_DATABASE_URL"),
    )
    EXPLICIT_REDIS_URL: str | None = Field(
        default=None,
        validation_alias=AliasChoices("REDIS_URL", "EXPLICIT_REDIS_URL"),
    )
    EXPLICIT_R2_ENDPOINT_URL: str | None = Field(
        default=None,
        validation_alias=AliasChoices("R2_ENDPOINT_URL", "EXPLICIT_R2_ENDPOINT_URL"),
    )

    # Local Docker Defaults (Development)
    LOCAL_DATABASE_URL: str = "postgresql://postgres:postgres@localhost:5432/yaadein"
    LOCAL_REDIS_URL: str = "redis://localhost:6379/0"
    LOCAL_R2_ENDPOINT_URL: str = "http://localhost:9000"

    # Production / Cloud Services
    SUPABASE_DATABASE_URL: str | None = None
    UPSTASH_REDIS_URL: str | None = None
    PROD_R2_ENDPOINT_URL: str | None = None

    # Browser origins allowed to call the API (JSON list in the environment).
    # Auth uses the Authorization header, so cookies/credentials are not needed.
CORS_ORIGINS=["https://dev.yaadein.online","https://www.yaadein.online","https://yaadein.online","http://localhost:3000"]

    # Public base URL that serves objects in the bucket (CDN or public R2 domain).
    # Falls back to "<R2_ENDPOINT_URL>/<R2_BUCKET_NAME>", which matches the thumbnail
    # URLs the workers already store.
    MEDIA_BASE_URL: str | None = None

    # Cloudflare R2 Storage credentials
    R2_BUCKET_NAME: str = "yaadein-bucket"
    R2_ACCESS_KEY_ID: str = "minioadmin"
    R2_SECRET_ACCESS_KEY: str = "minioadmin"

    # Supabase credentials
    SUPABASE_URL: str | None = None
    SUPABASE_KEY: str | None = None

    # Supabase JWT Secret
    SUPABASE_JWT_SECRET: str = (
        "dummy_supabase_jwt_secret_for_local_development_must_be_changed"
    )
    # Supabase JWKS URL (for asymmetric RS256 verification)
    SUPABASE_JWKS_URL: str | None = None

    # Razorpay (payments). Orders/verification return 503 until these are set.
    RAZORPAY_KEY_ID: str | None = None
    RAZORPAY_KEY_SECRET: str | None = None
    RAZORPAY_WEBHOOK_SECRET: str | None = None

    # Guest PIN gate: wrong/any attempts per (event, client IP) per window.
    # The counter resets on a correct PIN. Enforced via Redis (fails open if down).
    GUEST_PIN_MAX_ATTEMPTS: int = 5
    GUEST_PIN_WINDOW_SECONDS: int = 900

    # Face search: SFace cosine distance = 1 - cosine similarity. OpenCV's recommended
    # SFace cosine-similarity threshold is 0.363, i.e. a max distance of 0.637.
    FACE_MATCH_MAX_DISTANCE: float = 0.637
    FACE_SEARCH_RATE_LIMIT: int = 10
    FACE_SEARCH_RATE_WINDOW_SECONDS: int = 60
    # Live slug-availability checks in the invitation editor (per user).
    SLUG_CHECK_RATE_LIMIT: int = 30
    SLUG_CHECK_RATE_WINDOW_SECONDS: int = 60
    # Invitation photo uploads: each one is decoded and sent to Rekognition, so they
    # are limited per user. Unpaid drafts can upload too, hence the total cap.
    INVITATION_UPLOAD_RATE_LIMIT: int = 20
    INVITATION_UPLOAD_RATE_WINDOW_SECONDS: int = 600
    INVITATION_ASSETS_PER_USER_LIMIT: int = 60

    # AWS configuration (for Rekognition moderation)
    AWS_REGION: str = "us-east-1"
    AWS_ACCESS_KEY_ID: str | None = None
    AWS_SECRET_ACCESS_KEY: str | None = None

    # OpenCV Zoo YuNet & SFace models
    YUNET_MODEL_PATH: str = "models/weights/face_detection_yunet_2023mar.onnx"
    SFACE_MODEL_PATH: str = "models/weights/face_recognition_sface_2021dec.onnx"
    FACE_SCORE_THRESHOLD: float = 0.8

    # Customizable plan limits (max_count and max_size_bytes)
    PLAN_LIMITS: dict[str, dict[str, int | None]] = {
        "basic": {
            "max_count": 500,
            "max_size_bytes": 5 * 1024 * 1024 * 1024,  # 5 GB
        },
        "premium": {
            "max_count": None,
            "max_size_bytes": None,
        },
        "professional": {
            "max_count": None,
            "max_size_bytes": None,
        },
        "default": {
            "max_count": 500,
            "max_size_bytes": 5 * 1024 * 1024 * 1024,  # 5 GB
        },
    }

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT.lower() in ("production", "prod")

    @property
    def DATABASE_URL(self) -> str:
        if self.is_production:
            return (
                self.EXPLICIT_DATABASE_URL
                or self.SUPABASE_DATABASE_URL
                or self.LOCAL_DATABASE_URL
            )
        return self.EXPLICIT_DATABASE_URL or self.LOCAL_DATABASE_URL

    @property
    def REDIS_URL(self) -> str:
        if self.is_production:
            url = (
                self.EXPLICIT_REDIS_URL
                or self.UPSTASH_REDIS_URL
                or self.LOCAL_REDIS_URL
            )
        else:
            url = self.EXPLICIT_REDIS_URL or self.LOCAL_REDIS_URL

        if url.startswith("rediss://") and "ssl_cert_reqs" not in url:
            separator = "&" if "?" in url else "?"
            url = f"{url}{separator}ssl_cert_reqs=CERT_NONE"
        return url

    @property
    def R2_ENDPOINT_URL(self) -> str:
        if self.is_production:
            return (
                self.PROD_R2_ENDPOINT_URL
                or self.EXPLICIT_R2_ENDPOINT_URL
                or self.LOCAL_R2_ENDPOINT_URL
            )
        return self.EXPLICIT_R2_ENDPOINT_URL or self.LOCAL_R2_ENDPOINT_URL

    @property
    def effective_supabase_jwks_url(self) -> str | None:
        if self.SUPABASE_JWKS_URL:
            return self.SUPABASE_JWKS_URL
        if self.SUPABASE_URL:
            return f"{self.SUPABASE_URL.rstrip('/')}/auth/v1/.well-known/jwks.json"
        return None



settings = Settings()

