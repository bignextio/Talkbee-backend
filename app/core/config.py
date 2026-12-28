"""Central application configuration."""

from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Settings loaded from environment variables and ``.env``."""

    database_url: str
    # A base ending in "/" is a path prefix: https://emotalker.com/go/ref/<CODE>.
    REFERRAL_LINK_BASE_URL: str = "https://emotalker.com/go/ref/"
    # The REFERRAL_* amounts below only seed referral_settings on first migration;
    # afterwards admins change them in Referral Management.
    REFERRAL_CLAIM_WINDOW_HOURS: int = Field(default=24, ge=1, le=168)
    REFERRAL_REFERRER_COINS: int = Field(default=100, ge=1)
    REFERRAL_REFERRED_COINS: int = Field(default=50, ge=1)
    REFERRAL_MIN_CALL_SECONDS: int = Field(default=60, ge=60)
    # Shared with the Cloudflare referral-link Worker; empty disables click tracking.
    REFERRAL_WORKER_SECRET: SecretStr = Field(default_factory=lambda: SecretStr(""))
    REFERRAL_RATE_LIMIT_MAX_REQUESTS: int = Field(default=20, ge=1)
    REFERRAL_RATE_LIMIT_WINDOW_SECONDS: int = Field(default=600, ge=1)
    LIVEKIT_URL: str = ""
    LIVEKIT_API_KEY: str = ""
    LIVEKIT_API_SECRET: str = ""
    LIVEKIT_PARTICIPANT_TOKEN_TTL_SECONDS: int = Field(default=600, ge=60, le=3600)
    REDIS_URL: str = ""
    REDIS_DISABLE_SSL_VERIFY: bool = False
    REPORT_RATE_LIMIT_MAX_REQUESTS: int = Field(default=5, ge=1)
    REPORT_RATE_LIMIT_WINDOW_SECONDS: int = Field(default=3600, ge=1)
    # Call diagnostic logs uploaded by each phone in a call.
    CALL_DIAGNOSTIC_RETENTION_DAYS: int = Field(default=30, ge=1, le=365)
    CALL_DIAGNOSTIC_MAX_LINES_PER_CALL_USER: int = Field(default=3000, ge=100, le=20000)
    CALL_DIAGNOSTIC_UPLOAD_WINDOW_HOURS: int = Field(default=48, ge=1, le=720)
    HOST_PRESENCE_HEARTBEAT_SECONDS: int = Field(default=25, ge=1)
    HOST_PRESENCE_TTL_SECONDS: int = Field(default=75, ge=1)
    HOST_PRESENCE_RECONNECT_GRACE_SECONDS: int = Field(default=10, ge=0)
    HOST_PRESENCE_RESERVATION_TTL_SECONDS: int = Field(default=60, ge=1)
    HOST_PRESENCE_WS_TICKET_TTL_SECONDS: int = Field(default=60, ge=1)
    CALL_RING_TIMEOUT_SECONDS: int = Field(default=30, ge=1)
    # Background availability: a host who is accepting calls stays reachable
    # through push notifications after the app closes. Renewed whenever the
    # app registers its push token; ends when the host turns calls off.
    HOST_PUSH_PRESENCE_TTL_SECONDS: int = Field(default=7 * 24 * 3600, ge=60)
    # Turn calls off after this many unanswered calls in a row.
    HOST_MISSED_CALLS_LIMIT: int = Field(default=3, ge=1, le=20)
    # Firebase Cloud Messaging (Android calls, iPhone notices). Service
    # account JSON, inline or as a file path. Empty disables FCM.
    FIREBASE_PROJECT_ID: str = ""
    FIREBASE_SERVICE_ACCOUNT_JSON: SecretStr = Field(default_factory=lambda: SecretStr(""))
    FIREBASE_SERVICE_ACCOUNT_FILE: str = ""
    # Apple VoIP pushes (iPhone ringing via CallKit). APNS_PRIVATE_KEY is the
    # .p8 key contents; empty disables VoIP pushes.
    APNS_KEY_ID: str = ""
    APNS_TEAM_ID: str = ""
    APNS_PRIVATE_KEY: SecretStr = Field(default_factory=lambda: SecretStr(""))
    APNS_BUNDLE_ID: str = "com.emotalker.ios"
    APNS_USE_SANDBOX: bool = False
    PUSH_TIMEOUT_SECONDS: float = Field(default=10, gt=0, le=60)
    CALL_MINIMUM_INITIAL_BALANCE_MINUTES: int = Field(default=1, ge=1)
    CALL_BILLING_POLL_SECONDS: int = Field(default=5, ge=1, le=60)
    RAZORPAY_KEY_ID: str = ""
    RAZORPAY_KEY_SECRET: str = ""
    RAZORPAY_WEBHOOK_SECRET: str = ""
    RAZORPAY_API_BASE_URL: str = "https://api.razorpay.com/v1"
    RAZORPAY_TIMEOUT_SECONDS: float = Field(default=10, gt=0, le=60)
    OFFER_WORKER_POLL_SECONDS: int = Field(default=60, ge=5, le=3600)
    OFFER_GENERATION_BATCH_SIZE: int = Field(default=200, ge=1, le=5000)

    # Independent production gates. Synthetic renderer tests need no activation.
    WALLET_INVOICE_ISSUANCE_ENABLED: bool = False
    WALLET_INVOICE_EMAIL_ENABLED: bool = False
    WALLET_INVOICE_DOWNLOAD_ENABLED: bool = False
    WALLET_INVOICE_RENDER_ENABLED: bool = False
    # Test-only financial policy support; never enabled by default.
    WALLET_INVOICE_SYNTHETIC_POLICY_ENABLED: bool = False
    WALLET_INVOICE_LOCAL_SMTP_INSECURE_ENABLED: bool = False

    # Provider-neutral permanent invoice archive. ``none`` is the safe
    # default; adapters are selected without changing invoice business logic.
    WALLET_INVOICE_STORAGE_PROVIDER: Literal["none", "local"] = "none"
    WALLET_INVOICE_STORAGE_ROOT: str = ""

    # Account deletion email notification configuration.
    ACCOUNT_DELETION_EMAIL_ENABLED: bool = False
    ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED: bool = False

    ACCOUNT_DELETION_EMAIL_MAX_FAILURES: int = Field(
        default=10,
        ge=1,
        le=100,
    )

    ACCOUNT_DELETION_EMAIL_REMINDER_DAYS: int = Field(
        default=7, ge=1, le=29
    )

    ACCOUNT_DELETION_EMAIL_FINAL_REMINDER_HOURS: int = Field(
        default=24, ge=1, le=23 * 24
    )

    # Email delivery provider selection.
    EMAIL_PROVIDER: Literal["smtp", "resend"] = "smtp"

    # Resend email configuration.
    RESEND_ENABLED: bool = False

    # Dedicated signing secret for account deletion OTPs.
    ACCOUNT_DELETION_OTP_SECRET: SecretStr = Field(
        default_factory=lambda: SecretStr("")
    )

    RESEND_API_KEY: SecretStr = Field(
        default_factory=lambda: SecretStr("")
    )
    RESEND_FROM_EMAIL: str = "no-reply@emotalker.com"
    RESEND_FROM_NAME: str = "EmoTalker"
    RESEND_TIMEOUT_SECONDS: float = Field(
        default=10, gt=0, le=60
    )

    # Browser origins allowed to call the API with credentials (admin panel,
    # local development). Comma-separated, exact scheme://host[:port], no "*".
    CORS_ALLOWED_ORIGINS: str = (
        "https://admin.emotalker.com,"
        "http://localhost:5500,http://127.0.0.1:5500,"
        "http://localhost:5501,http://127.0.0.1:5501,"
        "http://localhost:3000"
    )

    # Website account deletion (/api/v1/account-deletion). Comma-separated.
    ACCOUNT_DELETION_ALLOWED_ORIGINS: str = (
        "https://emotalker.com,https://www.emotalker.com"
    )
    # Proxies whose X-Forwarded-For is trusted for the per-IP limits,
    # as IPs or CIDRs. Empty: the connecting address is used.
    ACCOUNT_DELETION_TRUSTED_PROXIES: str = ""
    # Allow a plaintext redis:// URL on a private network (e.g. Coolify's internal Redis).
    ACCOUNT_DELETION_ALLOW_PLAINTEXT_REDIS: bool = False

    # SMTP email configuration.
    SMTP_ENABLED: bool = False
    SMTP_HOST: str = ""
    SMTP_PORT: int = Field(default=587, ge=1, le=65535)
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: SecretStr = Field(
        default_factory=lambda: SecretStr("")
    )
    SMTP_FROM_EMAIL: str = ""
    SMTP_FROM_NAME: str = "Emotalker"
    SMTP_USE_TLS: bool = True
    SMTP_USE_SSL: bool = False
    SMTP_TIMEOUT_SECONDS: float = Field(
        default=10, gt=0, le=60
    )

    # Cashfree Secure ID (PAN, DigiLocker, UPI penny drop). Paid API calls.
    CASHFREE_CLIENT_ID: str = ""
    CASHFREE_CLIENT_SECRET: SecretStr = Field(
        default_factory=lambda: SecretStr("")
    )
    CASHFREE_API_VERSION: str = Field(
        default="2024-12-01", pattern=r"^\d{4}-\d{2}-\d{2}$"
    )
    CASHFREE_ENV: Literal["sandbox", "production"] = "sandbox"
    CASHFREE_TIMEOUT: float = Field(default=30, gt=0, le=120)
    # Consent purpose sent with each UPI penny drop (Cashfree: 20-100 chars).
    # Plain words and spaces, like Cashfree's own example.
    CASHFREE_UPI_CONSENT_PURPOSE: str = Field(
        default="Verify host UPI ID for EmoTalker payouts",
        min_length=20,
        max_length=100,
        pattern=r"^[A-Za-z0-9 .&/_-]+$",
    )
    # Where DigiLocker sends the user after consent (optional).
    CASHFREE_DIGILOCKER_REDIRECT_URL: str = ""
    PAN_NAME_MATCH_THRESHOLD: int = Field(default=80, ge=1, le=100)
    UPI_NAME_MATCH_THRESHOLD: int = Field(default=80, ge=1, le=100)
    # 64 hex characters (openssl rand -hex 32). Encrypts stored PAN and
    # bank account numbers and keys their lookup hashes.
    KYC_ENCRYPTION_KEY: SecretStr = Field(
        default_factory=lambda: SecretStr("")
    )
    # Paid verification requests per user, per kind (PAN/UPI/DigiLocker).
    KYC_VERIFICATION_RATE_LIMIT_MAX_REQUESTS: int = Field(default=5, ge=1)
    KYC_VERIFICATION_RATE_LIMIT_WINDOW_SECONDS: int = Field(default=3600, ge=60)
    # Bank account verification (Cashfree Reverse Penny Drop) status refreshes
    # per user. Status checks are free at Cashfree but rate limited there.
    BANK_VERIFICATION_REFRESH_RATE_LIMIT_MAX_REQUESTS: int = Field(default=20, ge=1)
    BANK_VERIFICATION_REFRESH_RATE_LIMIT_WINDOW_SECONDS: int = Field(default=600, ge=10)
    # Extra attempts for a status check after a timeout, network error, 429 or 5xx.
    BANK_VERIFICATION_STATUS_RETRIES: int = Field(default=2, ge=0, le=5)
    # A successful result for the same PAN/VPA is reused for this long
    # instead of paying for a new verification.
    KYC_RESULT_REUSE_DAYS: int = Field(default=30, ge=0)
    # Keep the DigiLocker-issued PAN PDF (encrypted) when a host verifies
    # through DigiLocker. Cashfree's link to it expires after 48 hours.
    KYC_STORE_PAN_PDF: bool = True
    KYC_PAN_PDF_MAX_BYTES: int = Field(default=5 * 1024 * 1024, ge=1024, le=20 * 1024 * 1024)

    # Cloudflare R2 for profile photos (S3 API). Create an R2 API token with
    # Object Read & Write on the bucket; R2_PUBLIC_BASE_URL is the bucket's
    # public custom domain (or r2.dev URL), without a trailing slash.
    R2_ACCOUNT_ID: str = Field(default="", pattern=r"^[A-Za-z0-9]*$", max_length=64)
    R2_ACCESS_KEY_ID: str = Field(default="", pattern=r"^[A-Za-z0-9]*$", max_length=128)
    R2_SECRET_ACCESS_KEY: SecretStr = Field(default_factory=lambda: SecretStr(""))
    R2_BUCKET: str = Field(default="", pattern=r"^[a-z0-9-]*$", max_length=63)
    R2_PUBLIC_BASE_URL: str = Field(default="", max_length=200)
    PROFILE_PHOTO_MAX_BYTES: int = Field(default=2 * 1024 * 1024, ge=50 * 1024, le=10 * 1024 * 1024)
    # A refresh token just swapped for a new one is still accepted this long,
    # so a phone that lost the reply (signal drop, app suspended) or sent two
    # refreshes at once isn't signed out. 0 turns this off.
    REFRESH_TOKEN_REUSE_GRACE_SECONDS: int = Field(default=60, ge=0, le=300)

    @property
    def r2_public_base_problem(self) -> str | None:
        """Why R2_PUBLIC_BASE_URL can't serve photos to the app, or None."""
        url = self.R2_PUBLIC_BASE_URL
        if not url.startswith("https://"):
            return "R2_PUBLIC_BASE_URL must start with https://"
        if ".r2.cloudflarestorage.com" in url:
            # The S3 API endpoint needs signed requests; phones can't load it.
            return ("R2_PUBLIC_BASE_URL is the private S3 endpoint; use the bucket's public "
                    "r2.dev URL or custom domain from the bucket's Settings > Public access")
        return None

    @property
    def r2_configured(self) -> bool:
        return bool(
            self.R2_ACCOUNT_ID and self.R2_ACCESS_KEY_ID and self.R2_SECRET_ACCESS_KEY.get_secret_value()
            and self.R2_BUCKET and self.r2_public_base_problem is None
        )

    # Cloudflare Realtime TURN. Use the TURN key's ID and its API token
    # (shown once when the key is created), not a Connection API app.
    CLOUDFLARE_TURN_ENABLED: bool = False
    CLOUDFLARE_TURN_KEY_ID: str = Field(default="", pattern=r"^[A-Za-z0-9_-]*$", max_length=128)
    CLOUDFLARE_TURN_KEY_API_TOKEN: SecretStr = Field(
        default_factory=lambda: SecretStr("")
    )
    # Credential lifetime in seconds. Cloudflare allows 60 to 172800 (48 hours).
    CLOUDFLARE_TURN_TTL: int = Field(default=86400, ge=60, le=172800)
    CLOUDFLARE_TURN_TIMEOUT_SECONDS: float = Field(default=10, gt=0, le=30)
    # Credential requests per user per window (Redis).
    CLOUDFLARE_TURN_RATE_LIMIT_MAX_REQUESTS: int = Field(default=30, ge=1)
    CLOUDFLARE_TURN_RATE_LIMIT_WINDOW_SECONDS: int = Field(default=600, ge=10)

    # Global call pricing: every host charges the same. 1 coin is worth
    # COIN_VALUE_PAISE paise (100 = Rs 1), so 10 coins per minute = Rs 10.
    CALL_AUDIO_COINS_PER_MINUTE: int = Field(default=10, ge=1, le=10000)
    CALL_VIDEO_COINS_PER_MINUTE: int = Field(default=20, ge=1, le=10000)
    COIN_VALUE_PAISE: int = Field(default=100, ge=1, le=100000)
    # Share of each billed minute credited to the host, in rupees.
    HOST_EARNINGS_PERCENT: int = Field(default=50, ge=0, le=100)
    # Earnings become withdrawable this many days after the call minute.
    HOST_EARNINGS_HOLD_DAYS: int = Field(default=7, ge=0, le=90)

    # Host payouts through Cashfree Payouts (UPI). Separate keys from
    # Secure ID verification; admin approval sends the money.
    PAYOUTS_ENABLED: bool = False
    PAYOUT_MIN_AMOUNT_INR: int = Field(default=500, ge=1)
    PAYOUT_MAX_AMOUNT_INR: int = Field(default=100000, ge=1)
    CASHFREE_PAYOUT_CLIENT_ID: str = ""
    CASHFREE_PAYOUT_CLIENT_SECRET: SecretStr = Field(
        default_factory=lambda: SecretStr("")
    )
    CASHFREE_PAYOUT_ENV: Literal["sandbox", "production"] = "sandbox"
    CASHFREE_PAYOUT_API_VERSION: str = Field(
        default="2024-01-01", pattern=r"^\d{4}-\d{2}-\d{2}$"
    )
    CASHFREE_PAYOUT_TIMEOUT: float = Field(default=30, gt=0, le=120)
    # Optional 2FA public key (PEM) when the server IP is not whitelisted.
    # "\n" escapes are accepted so it fits on one .env line.
    CASHFREE_PAYOUT_PUBLIC_KEY: SecretStr = Field(
        default_factory=lambda: SecretStr("")
    )

    @property
    def cashfree_payout_base_url(self) -> str:
        host = (
            "https://api.cashfree.com"
            if self.CASHFREE_PAYOUT_ENV == "production"
            else "https://sandbox.cashfree.com"
        )
        return f"{host}/payout"

    @model_validator(mode="after")
    def validate_payout_limits(self):
        if self.PAYOUT_MIN_AMOUNT_INR > self.PAYOUT_MAX_AMOUNT_INR:
            raise ValueError("PAYOUT_MIN_AMOUNT_INR must not exceed PAYOUT_MAX_AMOUNT_INR")
        return self

    @property
    def cloudflare_turn_configured(self) -> bool:
        return bool(
            self.CLOUDFLARE_TURN_KEY_ID.strip()
            and self.CLOUDFLARE_TURN_KEY_API_TOKEN.get_secret_value().strip()
        )

    @property
    def cashfree_verification_base_url(self) -> str:
        host = (
            "https://api.cashfree.com"
            if self.CASHFREE_ENV == "production"
            else "https://sandbox.cashfree.com"
        )
        return f"{host}/verification"

    @property
    def cors_allowed_origins(self) -> list[str]:
        # Browsers send Origin without a trailing slash; tolerate one in config.
        return [
            origin.strip().rstrip("/")
            for origin in self.CORS_ALLOWED_ORIGINS.split(",")
            if origin.strip()
        ]

    @field_validator("CORS_ALLOWED_ORIGINS")
    @classmethod
    def validate_cors_allowed_origins(cls, value: str) -> str:
        # Credentials are allowed, so a wildcard or a malformed entry must
        # fail at startup rather than silently reject every preflight.
        # A field validator keeps other settings out of the error message.
        for origin in (part.strip().rstrip("/") for part in value.split(",")):
            if not origin:
                continue
            parsed = urlsplit(origin)
            if (
                "*" in origin
                or parsed.scheme not in ("http", "https")
                or not parsed.hostname
                or parsed.path
                or parsed.query
                or parsed.fragment
                or parsed.username
                or parsed.password
            ):
                raise ValueError(
                    "CORS_ALLOWED_ORIGINS entries must be exact origins like "
                    "https://admin.example.com (no '*', path or query)"
                )
        return value

    @property
    def account_deletion_allowed_origins(self) -> list[str]:
        return [
            origin.strip()
            for origin in self.ACCOUNT_DELETION_ALLOWED_ORIGINS.split(",")
            if origin.strip()
        ]

    @property
    def account_deletion_trusted_proxies(self) -> list[str]:
        return [
            proxy.strip()
            for proxy in self.ACCOUNT_DELETION_TRUSTED_PROXIES.split(",")
            if proxy.strip()
        ]

    @model_validator(mode="after")
    def validate_account_deletion_email_schedule(self):
        """Validate enabled account deletion reminder intervals."""

        if (
            self.ACCOUNT_DELETION_EMAIL_ENABLED
            and self.ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED
        ):
            reminder_hours = (
                self.ACCOUNT_DELETION_EMAIL_REMINDER_DAYS * 24
            )

            final_reminder_hours = (
                self.ACCOUNT_DELETION_EMAIL_FINAL_REMINDER_HOURS
            )

            if final_reminder_hours >= reminder_hours:
                raise ValueError(
                    "The final account deletion reminder must "
                    "occur after the first reminder."
                )

        return self

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
