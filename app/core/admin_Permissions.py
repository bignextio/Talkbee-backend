from enum import StrEnum


class AdminRole(StrEnum):
    SUPER_ADMIN = "super_admin"
    ADMIN = "admin"
    SUPPORT = "support"
    FINANCE = "finance"


ROLE_PERMISSIONS: dict[AdminRole, set[str]] = {
    AdminRole.SUPER_ADMIN: {
        "admins.read",
        "admins.create",
        "admins.update",
        "admins.reset_password",
        "audit_logs.read",
        "users.read",
        "users.block",
        "wallets.read",
        "wallets.adjust",
        "users.update",
        "users.delete",
        "offers.read",
        "offers.manage",
        # Host PAN PDFs (identity documents).
        "kyc_documents.read",
        # Host payouts: approving sends money through Cashfree.
        "payouts.read",
        "payouts.manage",
        # Registration bonus campaigns credit promotional coins.
        "marketing.read",
        "marketing.manage",
        # Referral program settings; approving a held referral credits coins.
        "referrals.read",
        "referrals.manage",
        # Customer invoices (buyer name, email, address); downloads are audited.
        "invoices.read",
        # Host bank account verifications (masked account, holder name).
        "bank_verifications.read",
        # Per-call diagnostic logs from both phones (device, permissions, errors).
        "call_logs.read",
        "notifications.read",
        "notifications.send",
        # Popups shown when the app opens (offers and alerts).
        "popups.read",
        "popups.write",
        "app_updates.read",
        "app_updates.write",
    },
    AdminRole.ADMIN: {
    },
    AdminRole.SUPPORT: {
        "users.block",
        "call_logs.read",
    },
    AdminRole.FINANCE: {
        "wallets.adjust",
        "offers.read",
        "payouts.read",
        "payouts.manage",
        "marketing.read",
        "referrals.read",
        "invoices.read",
        "bank_verifications.read",
    },
}


def has_permission(role: AdminRole, permission: str) -> bool:
    return permission in ROLE_PERMISSIONS.get(role, set())


def require_permission(permission: str):
    from fastapi import Depends, status
    from app.core.admin_dependencies import get_current_admin
    from app.core.exceptions import LocalizedHTTPException

    def check_permission(admin=Depends(get_current_admin)):
        try:
            role = AdminRole(admin.role)
        except ValueError:
            role = None
        if role is None or not has_permission(role, permission):
            raise LocalizedHTTPException(status_code=status.HTTP_403_FORBIDDEN, message_key="auth.unauthorized")
        return admin
    return check_permission
