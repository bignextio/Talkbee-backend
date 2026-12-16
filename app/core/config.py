"""Central application configuration."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Settings loaded from environment variables and ``.env``."""

    database_url: str
    REFERRAL_LINK_BASE_URL: str = "https://talkbee.app/referral"
    REFERRAL_CLAIM_WINDOW_HOURS: int = Field(default=24, ge=1, le=168)
    REFERRAL_REFERRER_COINS: int = Field(default=100, ge=1)
    REFERRAL_REFERRED_COINS: int = Field(default=50, ge=1)
    REFERRAL_MIN_CALL_SECONDS: int = Field(default=60, ge=60)
    LIVEKIT_URL: str = ""
    LIVEKIT_API_KEY: str = ""
    LIVEKIT_API_SECRET: str = ""
    LIVEKIT_PARTICIPANT_TOKEN_TTL_SECONDS: int = Field(default=600, ge=60, le=3600)
    REDIS_URL: str = ""
    REDIS_DISABLE_SSL_VERIFY: bool = False
    REPORT_RATE_LIMIT_MAX_REQUESTS: int = Field(default=5, ge=1)
    REPORT_RATE_LIMIT_WINDOW_SECONDS: int = Field(default=3600, ge=1)
    HOST_PRESENCE_HEARTBEAT_SECONDS: int = Field(default=25, ge=1)
    HOST_PRESENCE_TTL_SECONDS: int = Field(default=75, ge=1)
    HOST_PRESENCE_RECONNECT_GRACE_SECONDS: int = Field(default=10, ge=0)
    HOST_PRESENCE_RESERVATION_TTL_SECONDS: int = Field(default=60, ge=1)
    HOST_PRESENCE_WS_TICKET_TTL_SECONDS: int = Field(default=60, ge=1)
    CALL_RING_TIMEOUT_SECONDS: int = Field(default=30, ge=1)
    CALL_MINIMUM_INITIAL_BALANCE_MINUTES: int = Field(default=1, ge=1)
    CALL_BILLING_POLL_SECONDS: int = Field(default=5, ge=1, le=60)
    RAZORPAY_KEY_ID: str = ""
    RAZORPAY_KEY_SECRET: str = ""
    RAZORPAY_WEBHOOK_SECRET: str = ""
    RAZORPAY_API_BASE_URL: str = "https://api.razorpay.com/v1"
    RAZORPAY_TIMEOUT_SECONDS: float = Field(default=10, gt=0, le=60)
    OFFER_WORKER_POLL_SECONDS: int = Field(default=60, ge=5, le=3600)
    OFFER_GENERATION_BATCH_SIZE: int = Field(default=200, ge=1, le=5000)
    # Account deletion from https://emotalker.com/delete-account.html
    ACCOUNT_DELETION_OTP_SECRET: str = ""
    ACCOUNT_DELETION_OTP_TTL_SECONDS: int = Field(default=600, ge=60, le=3600)
    ACCOUNT_DELETION_OTP_MAX_ATTEMPTS: int = Field(default=5, ge=1, le=10)
    ACCOUNT_DELETION_RESEND_AFTER_SECONDS: int = Field(default=60, ge=10, le=900)
    ACCOUNT_DELETION_REQUESTS_PER_EMAIL_HOUR: int = Field(default=3, ge=1)
    ACCOUNT_DELETION_REQUESTS_PER_IP_HOUR: int = Field(default=10, ge=1)
    ACCOUNT_DELETION_CONFIRMS_PER_IP_HOUR: int = Field(default=20, ge=1)
    ACCOUNT_DELETION_RETENTION_DAYS: int = Field(default=1095, ge=180)
    ACCOUNT_DELETION_TRUSTED_PROXIES: str = "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,127.0.0.1/32"
    ACCOUNT_DELETION_ALLOWED_ORIGINS: str = "https://emotalker.com,https://www.emotalker.com"
    # Transactional email through Resend (https://resend.com)
    RESEND_API_KEY: str = ""
    RESEND_API_URL: str = "https://api.resend.com/emails"
    MAIL_FROM: str = "EmoTalker <no-reply@emotalker.com>"
    MAIL_REPLY_TO: str = "info@bignext.io"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
