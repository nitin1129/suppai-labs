from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

WEAK_SECRETS = {"", "change-me", "replace-with-a-long-random-string-of-32-plus-chars"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    mongo_uri: str = "mongodb://localhost:27017"
    mongo_db: str = "suppai_labs"
    # Multi-document transactions need a replica set (Atlas has one). Turn off for a plain local mongod.
    use_transactions: bool = True

    # Signs the admin and lab tokens this service issues. Not shared with any other app.
    jwt_secret: str
    # The secret the main SuppAI app signs member tokens with. Used only to verify member tokens.
    member_jwt_secret: str
    jwt_algorithm: str = "HS256"
    jwt_issuer: str = "suppai-labs"
    access_token_minutes: int = 60 * 12

    cors_origins: str = "https://suppai.in,https://www.suppai.in,http://localhost:3000"
    # Set true when running behind a reverse proxy (Nginx, Render, Railway) so client IPs come from X-Forwarded-For.
    trust_proxy: bool = False

    invite_link_base: str = "https://suppai.in/lab/set-password"
    invite_expiry_hours: int = 24

    login_max_failures: int = 5
    login_lock_minutes: int = 15

    # KYC files and reports are stored in MongoDB GridFS (bucket "files"); links to them expire after this many seconds.
    signed_url_seconds: int = 300
    public_base_url: str = "http://localhost:8000"

    max_upload_mb: int = 10
    max_documents_per_application: int = 15
    max_other_documents: int = 5
    draft_retention_days: int = 30

    # Bookings
    slot_minutes: int = 30
    default_slot_capacity: int = 5
    # Online orders that are not paid within this time are cancelled and the slot is freed.
    payment_window_minutes: int = 30

    # Razorpay (leave empty to accept cash bookings only)
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    razorpay_webhook_secret: str = ""

    # Notifications. Any channel left unconfigured is skipped.
    notifications_enabled: bool = True
    notify_poll_seconds: int = 10
    notify_max_attempts: int = 5
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "SuppAI <no-reply@suppai.in>"
    smtp_ssl: bool = False  # true for port 465
    msg91_auth_key: str = ""
    msg91_sms_template_id: str = ""
    whatsapp_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_template: str = "suppai_update"
    whatsapp_template_lang: str = "en"

    # Background jobs (notifications, expiring unpaid orders, draft cleanup). Turn off on extra replicas if you like.
    run_background_jobs: bool = True

    @field_validator("jwt_secret", "member_jwt_secret")
    @classmethod
    def strong_secret(cls, v: str, info):
        if v in WEAK_SECRETS or len(v) < 32:
            raise ValueError(f"{info.field_name.upper()} must be a random string of at least 32 characters")
        return v

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def razorpay_enabled(self) -> bool:
        return bool(self.razorpay_key_id and self.razorpay_key_secret)


@lru_cache
def get_settings() -> Settings:
    return Settings()
