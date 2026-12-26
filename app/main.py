
import asyncio
import logging
from contextlib import asynccontextmanager
from app.core.exceptions import LocalizedHTTPException

from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from app.api.routes.warnings import router as warnings_router
from fastapi import Depends, FastAPI, Request
from app.core.localization import get_request_language, translate
from fastapi.openapi.utils import get_openapi
from fastapi.openapi.docs import (
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from app.core.swagger import (
    get_section_tag,
    get_section_openapi,
)
from app.core.exception_handlers import (
    localized_http_exception_handler,
    localized_framework_http_exception_handler,
    localized_request_validation_handler,
)
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from app.core.database import engine

from app.api.routes.auth import router as auth_router
from app.api.routes.reports import router as reports_router
from app.api.routes.admin_reports import router as admin_reports_router
from app.api.routes.admin import router as admin_router
from app.api.routes.host_presence import router as host_presence_router
from app.api.routes.profile import router as profile_router
from app.api.routes.languages import router as languages_router
from app.api.routes.support_tickets import router as support_tickets_router
from app.api.routes.hosts import router as hosts_router
from app.api.routes.calls import router as calls_router
from app.api.routes.call_diagnostics import router as call_diagnostics_router
from app.api.routes.host_calls import router as host_calls_router
from app.api.routes.wallet import router as wallet_router
from app.api.routes.invoices import router as invoices_router
from app.api.routes.wallet_offers import router as wallet_offers_router
from app.api.routes.admin_kyc import router as admin_kyc_router
from app.api.routes.admin_bank_verifications import router as admin_bank_verifications_router
from app.api.routes.admin_invoices import router as admin_invoices_router
from app.api.routes.admin_offers import router as admin_offers_router
from app.api.routes.admin_marketing import router as admin_marketing_router
from app.api.routes.devices import router as devices_router
from app.api.routes.popups import router as popups_router
from app.api.routes.app_version import router as app_version_router
from app.core.app_version_middleware import AppVersionMiddleware
from app.api.routes.referrals import router as referrals_router
from app.api.routes.referrals_v1 import router as referrals_v1_router
from app.api.routes.admin_referrals import router as admin_referrals_router
from app.api.routes.admin_marketing_campaigns import router as admin_marketing_campaigns_router
from app.api.routes.account_deletion import router as account_deletion_router
from app.api.routes.account_deletion_web import (
    PREFIX as ACCOUNT_DELETION_WEB_PREFIX,
    router as account_deletion_web_router,
)
from app.api.routes.host_earnings import router as host_earnings_router
from app.api.routes.kyc_verification import router as kyc_verification_router
from app.api.routes.bank_verification import router as bank_verification_router
from app.api.routes.turn import router as turn_router
from app.api.routes.pricing import router as pricing_router
from app.api.routes.host_payouts import router as host_payouts_router
from app.api.routes.admin_payouts import router as admin_payouts_router
from app.api.routes.admin_host_earnings import router as admin_host_earnings_router
from app.api.routes.payout_webhooks import router as payout_webhooks_router
from app.services.cashfree_client import close_cashfree_client
from app.services.cloudflare_turn_service import close_turn_service
from app.services.cashfree_payout_client import close_cashfree_payout_client
from app.api.routes.livekit_webhooks import router as livekit_webhooks_router
from app.core.redis import RedisConnectionManager
from app.services.livekit_service import LiveKitService
from app.services.presence_service import PresenceService
from fastapi.middleware.cors import CORSMiddleware
from app.core.config import settings
from app.core.scoped_cors import PathScopedCORSMiddleware
from app.core.sensitive_response_middleware import (
    SensitiveResponseMiddleware,
)

logger = logging.getLogger(__name__)



@asynccontextmanager
async def lifespan(application: FastAPI):
    """Initialize shared LiveKit and Redis clients for the process lifetime."""
    try:
        livekit_service = LiveKitService()
    except RuntimeError as exc:
        # Keep the REST API available; only LiveKit-dependent endpoints return 503.
        logger.warning("LiveKit service is unavailable (%s)", type(exc).__name__)
        livekit_service = None
    if settings.CLOUDFLARE_TURN_ENABLED and not settings.cloudflare_turn_configured:
        # The API still starts; /api/v1/turn/credentials answers 503.
        logger.error(
            "CLOUDFLARE_TURN_ENABLED is true but CLOUDFLARE_TURN_KEY_ID or "
            "CLOUDFLARE_TURN_KEY_API_TOKEN is missing"
        )
    redis_manager = RedisConnectionManager()
    cleanup_task = None
    try:
        redis_client = await redis_manager.connect()
        presence_service = PresenceService(redis_client)
        application.state.livekit_service = livekit_service
        application.state.redis = redis_client
        application.state.presence_service = presence_service
        cleanup_task = asyncio.create_task(presence_service.cleanup_loop())
        logger.info(
            "Host presence cleanup task started heartbeat_seconds=%d ttl_seconds=%d reconnect_grace_seconds=%d",
            getattr(presence_service, "heartbeat_seconds", 0),
            getattr(presence_service, "ttl_seconds", 0),
            getattr(presence_service, "reconnect_grace_seconds", 0),
        )
        yield
    finally:
        if cleanup_task is not None:
            cleanup_task.cancel()
            await asyncio.gather(cleanup_task, return_exceptions=True)
        try:
            await redis_manager.close()
        finally:
            try:
                if livekit_service is not None:
                    await livekit_service.aclose()
            finally:
                try:
                    await close_cashfree_client()
                finally:
                    try:
                        await close_turn_service()
                    finally:
                        await close_cashfree_payout_client()


app = FastAPI(
    title="TalkBee Backend API",
    description=(
        "REST API for TalkBee authentication, profiles, host listings and presence, "
        "support tickets, audio/video call management, and LiveKit participant tokens. "
        "Protected routes use the documented Bearer access token unless stated otherwise. "
        "Host WebSocket connection details are in `docs/websocket-api.md`. Wallet funding, "
        "Coin wallet balance/history, coin package browsing, purchases, rupee host earnings and host payouts (Cashfree Payouts) are available."
    ),
    version="1.0.0",
    openapi_tags=[
        {"name": "Referrals", "description": "Referral codes, attribution, statistics, history, and wallet bonus rewards."},
        {"name": "Authentication", "description": "Google sign-in, access-token refresh, logout, and the authenticated account shortcut."},
        {"name": "Admin", "description": "Admin authentication, account management, permission protected operations, and audit logs."},
        {"name": "Profile", "description": "Authenticated TalkBee user profile information."},
        {"name": "Languages", "description": "Selectable languages and the authenticated user's multi-language selection."},
        {"name": "Support", "description": "Create and list support tickets belonging to the authenticated user."},
        {"name": "Hosts", "description": "Create and manage host profiles, discover active hosts, and view public host details."},
        {"name": "Host Presence", "description": "Host online presence, accepting-calls preference, and single-use WebSocket tickets."},
        {"name": "Host Calls", "description": "Recover active incoming calls assigned to the authenticated host."},
        {"name": "Calls", "description": "Start, accept, reject, cancel, and authorize access to audio/video calls."},
        {"name": "LiveKit", "description": "Issue short-lived, room-scoped LiveKit participant tokens for accepted calls."},
        {"name": "TURN", "description": "Short-lived Cloudflare TURN credentials (iceServers) for WebRTC calls. Signed-in users only; never cached or stored."},
        {"name": "LiveKit Webhooks", "description": "Process signed LiveKit participant and room lifecycle notifications used to start and reconcile billing."},
        {"name": "Wallet", "description": "Read the authenticated user's integer coin balance and wallet transaction ledger."},
        {"name": "Wallet Offers", "description": "Personalized coin package offers for the authenticated user: list, track, dismiss and buy through the Razorpay purchase flow."},
        {"name": "Admin Offers", "description": "Personalized offer analytics, engine settings, rule configuration and campaigns. Requires admin offer permissions."},
        {"name": "Admin Marketing", "description": "Registration bonus coins: global default and campaign configuration, and bonus analytics. Requires marketing permissions."},
        {"name": "Admin Marketing Campaigns", "description": "Marketing referral campaigns (QR, influencer, social, college, affiliate, offline): codes, links, print batches, independent rewards and qualification, fraud limits, expenses, analytics and CSV export. Requires marketing permissions."},
        {"name": "Admin Referrals", "description": "Referral Management: program settings, funnel statistics, referral search, CSV export, and approval or rejection of referrals held for review. Requires referrals permissions."},
        {"name": "Admin KYC", "description": "Host identity documents kept from DigiLocker PAN verification. Requires kyc_documents.read; every download is audited."},
        {"name": "Pricing", "description": "Global per-minute call prices in coins and rupees; hosts also see their share."},
        {"name": "Host Payouts", "description": "Hosts with verified PAN and UPI withdraw rupee earnings (minimum Rs 500 by default) and track payout status."},
        {"name": "Admin Payouts", "description": "Review host payouts: approve (sends money via Cashfree Payouts), reject, or refresh transfer status. Requires payouts.read / payouts.manage."},
        {"name": "Admin Host Earnings", "description": "Read-only host earnings for admins: balances per host, one host's payout eligibility, and the per-minute earnings ledger. Requires payouts.read."},
        {"name": "Payout Webhooks", "description": "Signed Cashfree Payouts transfer events. Not for app clients."},
        {"name": "Devices", "description": "Push tokens that let calls ring a phone while the app is closed."},
        {"name": "Popups", "description": "Offers and alerts the app shows when it opens, set in the admin panel."},
        {
            "name": "App Updates",
            "description": "Whether the installed app should update, from per-platform policies set in the admin "
            "panel. Apps send X-App-Platform, X-App-Version and X-App-Build; versions below the supported minimum "
            "get 426 Upgrade Required on other endpoints.",
        },
        {"name": "Host Earnings", "description": "Read the authenticated host's earnings in rupees (with legacy coin fields), including the hold period."},
        {"name": "Health", "description": "Service and database readiness checks."},
        {"name": "General", "description": "General API information."},
        {"name": "Reports","description": "User and host report submissions and personal report history."},
        {"name": "Admin Reports", "description": "Administrator report investigation, moderation and audit history."},
        {
       "name": "Warnings",
        "description": "Retrieve warnings issued to the authenticated account."},
        {
            "name": "Verification",
            "description": (
                "Hosts only: PAN verification (direct or DigiLocker) and UPI ID verification by "
                "penny drop for host payouts, verification history and the combined KYC status. "
                "Uses Cashfree Secure ID; every verification needs the host's explicit consent."
            ),
        },
        {
            "name": "Account Deletion",
            "description": (
                "Send an email OTP, verify the six-digit code, then submit the "
                "single-use authorization with the deletion request. "
                "Check deletion status or recover the account before the "
                "30-day UTC deadline. Finalization performs soft deletion."
            ),
        },

    ],
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)


def _documented_openapi():
    """Add consistent body/auth notes and localization header to REST operations."""
    if app.openapi_schema is not None:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
        tags=app.openapi_tags,
    )
    for path_item in schema.get("paths", {}).values():
        for operation in path_item.values():
            if not isinstance(operation, dict) or "responses" not in operation:
                continue
            description = operation.get("description", "").rstrip()
            if "requestBody" not in operation and "Request body:" not in description:
                description += "\n\nRequest body: none."
            if operation.get("security") and "Bearer access token" not in description:
                description += "\n\nAuthentication: Bearer access token required."
            operation["description"] = description
            if operation.get("security") and "401" not in operation["responses"]:
                operation["responses"]["401"] = {
                    "description": "Missing, invalid, or expired Bearer access token."
                }
            parameters = operation.setdefault("parameters", [])
            has_language_header = any(
                parameter.get("in") == "header"
                and parameter.get("name", "").casefold() == "accept-language"
                for parameter in parameters
            )
            if not has_language_header:
                parameters.append({
                    "name": "Accept-Language",
                    "in": "header",
                    "required": False,
                    "description": "Optional response language. Supported values: en, ml, kn, hi, ta, te.",
                    "schema": {
                        "type": "string",
                        "enum": ["en", "ml", "kn", "hi", "ta", "te"],
                    },
                    "example": "ml",
                })
    app.openapi_schema = schema
    return app.openapi_schema


app.openapi = _documented_openapi


# Register localized HTTP exception handler
app.add_exception_handler(
    LocalizedHTTPException,
    localized_http_exception_handler,
)

# Register localized request validation handler
app.add_exception_handler(
    RequestValidationError,
    localized_request_validation_handler,
)

# Register localized framework HTTP exception handler
app.add_exception_handler(
    StarletteHTTPException,
    localized_framework_http_exception_handler,
)


# Refuses unsupported app versions (426) before any route runs.
app.add_middleware(AppVersionMiddleware)

# CORS must wrap sanitized errors so allowed clients can read them.
app.add_middleware(SensitiveResponseMiddleware)

# CORS Configuration: admin panel and local development origins come from
# CORS_ALLOWED_ORIGINS. Mobile apps send no Origin and are unaffected.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept-Language"],
    expose_headers=["X-Total-Count", "X-Total-Pages", "X-Page", "X-Limit", "X-Has-Next", "X-Has-Previous"],
    max_age=600,
)

# The emotalker.com deletion page calls these endpoints from the browser.
# Added last so it answers their preflights; no cookies are involved.
app.add_middleware(
    PathScopedCORSMiddleware,
    prefix=ACCOUNT_DELETION_WEB_PREFIX,
    allow_origins=settings.account_deletion_allowed_origins,
    allow_credentials=False,
    allow_methods=["POST", "OPTIONS"],
    allow_headers=["Content-Type", "Accept-Language"],
    expose_headers=["Retry-After"],
    max_age=600,
)




# Register API Routers
app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(host_presence_router)
app.include_router(profile_router)
app.include_router(languages_router)
app.include_router(support_tickets_router)
app.include_router(hosts_router)
app.include_router(calls_router)
app.include_router(call_diagnostics_router)
app.include_router(host_calls_router)
app.include_router(wallet_offers_router)
app.include_router(wallet_router)
app.include_router(invoices_router)
app.include_router(admin_offers_router)
app.include_router(admin_marketing_router)
app.include_router(admin_marketing_campaigns_router)
app.include_router(devices_router)
app.include_router(popups_router)
app.include_router(app_version_router)
app.include_router(admin_kyc_router)
app.include_router(admin_bank_verifications_router)
app.include_router(admin_invoices_router)
app.include_router(referrals_router)
app.include_router(referrals_v1_router)
app.include_router(admin_referrals_router)
app.include_router(account_deletion_router)
app.include_router(account_deletion_web_router)
app.include_router(reports_router)
app.include_router(admin_reports_router)
app.include_router(host_earnings_router)
app.include_router(livekit_webhooks_router)
app.include_router(warnings_router)
app.include_router(kyc_verification_router)
app.include_router(bank_verification_router)
app.include_router(turn_router)
app.include_router(pricing_router)
app.include_router(host_payouts_router)
app.include_router(admin_payouts_router)
app.include_router(admin_host_earnings_router)
app.include_router(payout_webhooks_router)


# OAuth2 Redirect
@app.get(
    "/docs/oauth2-redirect",
    include_in_schema=False,
)
async def swagger_oauth2_redirect():
    return get_swagger_ui_oauth2_redirect_html()


# Custom Swagger UI
@app.get("/docs", include_in_schema=False, response_class=HTMLResponse)
@app.get("/docs/{section}", include_in_schema=False, response_class=HTMLResponse)
async def custom_swagger_ui(
    request: Request,
    section: str | None = None,
):
    root_path = request.scope.get("root_path", "").rstrip("/")

    if section is not None:
        tag = get_section_tag(section)
        openapi_url = f"{root_path}/openapi/{section}.json"
        title = f"{app.title} - {tag}"
    else:
        openapi_url = f"{root_path}{app.openapi_url}"
        title = f"{app.title} - API Documentation"

    swagger_response = get_swagger_ui_html(
        openapi_url=openapi_url,
        title=title,
        oauth2_redirect_url=f"{root_path}/docs/oauth2-redirect",
        swagger_js_url="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js",
        swagger_css_url="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css",
        swagger_ui_parameters={
            "persistAuthorization": True,
            "displayRequestDuration": True,
            "filter": True,
            "docExpansion": "none",
        },
    )

    html = swagger_response.body.decode("utf-8")

    custom_styles = """
    <style>
        body {
            background: #0b1120 !important;
            transition: background 0.2s ease;
        }

        body[data-theme="dark"] {
            background: #0b1120 !important;
        }

        body[data-theme="dark"] .swagger-ui {
            color: #e2e8f0;
        }

        body[data-theme="dark"] .swagger-ui .topbar {
            background: #111827;
            border-bottom: 1px solid #263247;
        }

        body[data-theme="dark"] .swagger-ui .info,
        body[data-theme="dark"] .swagger-ui .opblock-tag,
        body[data-theme="dark"] .swagger-ui .opblock .opblock-summary-description,
        body[data-theme="dark"] .swagger-ui label,
        body[data-theme="dark"] .swagger-ui p,
        body[data-theme="dark"] .swagger-ui h1,
        body[data-theme="dark"] .swagger-ui h2,
        body[data-theme="dark"] .swagger-ui h3,
        body[data-theme="dark"] .swagger-ui h4,
        body[data-theme="dark"] .swagger-ui td,
        body[data-theme="dark"] .swagger-ui th,
        body[data-theme="dark"] .swagger-ui .parameter__name,
        body[data-theme="dark"] .swagger-ui .parameter__type {
            color: #e2e8f0 !important;
        }

        body[data-theme="dark"] .swagger-ui .scheme-container,
        body[data-theme="dark"] .swagger-ui .opblock,
        body[data-theme="dark"] .swagger-ui section.models {
            background: #111827;
            border-color: #334155;
        }

        body[data-theme="dark"] .swagger-ui .opblock .opblock-section-header {
            background: #1e293b;
        }

        body[data-theme="dark"] .swagger-ui input,
        body[data-theme="dark"] .swagger-ui textarea,
        body[data-theme="dark"] .swagger-ui select {
            background: #1e293b;
            color: #f8fafc;
            border-color: #475569;
        }

        body[data-theme="dark"] .swagger-ui .model-box,
        body[data-theme="dark"] .swagger-ui .model {
            background: #1e293b;
        }

        body[data-theme="dark"] .swagger-ui .highlight-code,
        body[data-theme="dark"] .swagger-ui pre {
            background: #020617 !important;
            color: #e2e8f0 !important;
        }

        body[data-theme="dark"] .swagger-ui .btn {
            color: #e2e8f0;
        }

        body[data-theme="dark"] .swagger-ui .response-col_status {
            color: #e2e8f0;
        }

        body[data-theme="dark"] .swagger-ui .servers-title,
        body[data-theme="dark"] .swagger-ui .servers > label {
            color: #e2e8f0;
        }

        body[data-theme="dark"] .swagger-ui .model-title,
        body[data-theme="dark"] .swagger-ui .model-toggle,
        body[data-theme="dark"] .swagger-ui .prop-type,
        body[data-theme="dark"] .swagger-ui .prop-format {
            color: #e2e8f0 !important;
        }

        body[data-theme="light"] {
            background: #ffffff !important;
        }

        body[data-theme="light"] .swagger-ui {
            color: #1e293b;
        }

        body[data-theme="light"] .swagger-ui .topbar {
            background: #172554;
        }

        #talkbee-theme-toggle {
            position: fixed;
            top: 12px;
            right: 25px;
            z-index: 99999;
            padding: 9px 16px;
            border-radius: 8px;
            border: 1px solid #475569;
            background: #1e293b;
            color: white;
            cursor: pointer;
            font-size: 13px;
            font-weight: 600;
        }

        #talkbee-theme-toggle:hover {
            opacity: 0.85;
        }

        #bignext-footer {
            text-align: center;
            padding: 25px 15px;
            margin-top: 40px;
            border-top: 1px solid #334155;
            color: #94a3b8;
            font-size: 13px;
        }

        #bignext-footer strong {
            color: #38bdf8;
        }

        #bignext-footer a {
            color: inherit;
            text-decoration: none;
        }

        #bignext-footer a:hover {
            text-decoration: underline;
        }

        .swagger-ui .topbar-wrapper img {
            display: none;
        }

        .swagger-ui .topbar-wrapper .link:after {
            content: "TalkBee API";
            font-size: 20px;
            font-weight: 700;
            color: white;
        }
    </style>

    <script>
        (function () {
            const savedTheme =
                localStorage.getItem("talkbee-swagger-theme") || "dark";

            document.body.dataset.theme = savedTheme;

            document.addEventListener("DOMContentLoaded", function () {

                const toggle = document.createElement("button");
                toggle.id = "talkbee-theme-toggle";
                document.body.appendChild(toggle);

                function updateTheme() {
                    const current = document.body.dataset.theme;

                    toggle.textContent =
                        current === "dark"
                            ? "☀️ Light Mode"
                            : "🌙 Dark Mode";
                }

                toggle.addEventListener("click", function () {

                    const nextTheme =
                        document.body.dataset.theme === "dark"
                            ? "light"
                            : "dark";

                    document.body.dataset.theme = nextTheme;

                    localStorage.setItem(
                        "talkbee-swagger-theme",
                        nextTheme
                    );

                    updateTheme();
                });

                updateTheme();

                const footer = document.createElement("footer");

                footer.id = "bignext-footer";

                footer.innerHTML =
                    'Built with ❤️ by ' +
                    '<a href="https://www.bignext.io" ' +
                    'target="_blank" rel="noopener noreferrer">' +
                    '<strong>BigNext Technologies</strong></a>' +
                    ' | Powered by TalkBee';

                document.body.appendChild(footer);
            });
        })();
    </script>
    """

    html = html.replace("</body>", custom_styles + "</body>")

    return HTMLResponse(
        content=html,
        status_code=swagger_response.status_code,
    )


# Section-specific OpenAPI schemas
@app.get("/openapi/{section}.json", include_in_schema=False)
async def section_openapi(section: str):
    return JSONResponse(
        content=get_section_openapi(app, section)
    )


# Root Endpoint
@app.get("/", summary="API Welcome", description="Return a basic welcome message to confirm that the TalkBee API root is reachable.", tags=["General"], responses={200: {"description": "API welcome message.", "content":{"application/json":{"schema":{"type":"object","properties":{"message":{"type":"string"}},"required":["message"]},"example":{"message":"Welcome to TalkBee API"}}}}})
def home(language: str = Depends(get_request_language)):
    return {"message": translate("common.welcome", language)}


# Health and Readiness Check
@app.get(
    "/health",
    tags=["Health"],
    summary="Check API health and database readiness",
    description="Checks that the API process can execute a database connectivity query. This endpoint does not require authentication and returns 503 when the database check fails.",
    responses={
        200: {
            "description": "API is reachable and PostgreSQL responded to the readiness query.",
            "content": {"application/json": {"schema": {"type": "object", "properties": {"status": {"type": "string"}, "service": {"type": "string"}, "checks": {"type": "object"}}, "required": ["status", "service", "checks"]}, "example": {"status": "healthy", "service": "talkbee-backend", "checks": {"api": "healthy", "database": "healthy"}}}},
        },
        503: {
            "description": "PostgreSQL database is unavailable.",
            "content": {"application/json": {"example": {"status": "unhealthy", "service": "talkbee-backend", "checks": {"api": "healthy", "database": "unhealthy"}}}},
        }
    }
)
def health_check():
    try:
        # Check PostgreSQL connectivity
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))

        # Database is working
        return {
            "status": "healthy",
            "service": "talkbee-backend",
            "checks": {
                "api": "healthy",
                "database": "healthy"
            }
        }

    except SQLAlchemyError:
        # Database is unavailable
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "service": "talkbee-backend",
                "checks": {
                    "api": "healthy",
                    "database": "unhealthy"
                }
            }
        )
