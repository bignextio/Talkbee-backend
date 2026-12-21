from copy import deepcopy

from fastapi import FastAPI, HTTPException


SWAGGER_SECTIONS = {
    "referrals": "Referrals",
    "auth": "Authentication",
    "admin": "Admin",
    "profile": "Profile",
    "support": "Support",
    "hosts": "Hosts",
    "host-presence": "Host Presence",
    "host-calls": "Host Calls",
    "calls": "Calls",
    "livekit": "LiveKit",
    "livekit-webhooks": "LiveKit Webhooks",
    "wallet": "Wallet",
    "wallet-offers": "Wallet Offers",
    "admin-offers": "Admin Offers",
    "host-earnings": "Host Earnings",
    "health": "Health",
    "general": "General",
    "reports": "Reports",
    "admin-reports": "Admin Reports",
    "warnings": "Warnings",
    "account-deletion": "Account Deletion",
    "verification": "Verification",
    "turn": "TURN",
    "pricing": "Pricing",
    "host-payouts": "Host Payouts",
    "admin-payouts": "Admin Payouts",
    "payout-webhooks": "Payout Webhooks",
}


HTTP_METHODS = {
    "get",
    "post",
    "put",
    "patch",
    "delete",
    "options",
    "head",
    "trace",
}


def get_section_tag(section: str) -> str:
    """Return the OpenAPI tag for a Swagger section."""

    tag = SWAGGER_SECTIONS.get(section)

    if tag is None:
        raise HTTPException(
            status_code=404,
            detail="Swagger section not found.",
        )

    return tag


def get_section_openapi(app: FastAPI, section: str) -> dict:
    """Generate an OpenAPI schema for a specific API section."""

    tag = get_section_tag(section)

    # Copy the original schema without modifying it.
    schema = deepcopy(app.openapi())

    filtered_paths = {}

    for path, path_item in schema.get("paths", {}).items():

        filtered_operations = {
            method: operation
            for method, operation in path_item.items()
            if method in HTTP_METHODS
            and isinstance(operation, dict)
            and tag in operation.get("tags", [])
        }

        if filtered_operations:

            # Preserve path-level OpenAPI metadata.
            filtered_operations.update({
                key: value
                for key, value in path_item.items()
                if key not in HTTP_METHODS
            })

            filtered_paths[path] = filtered_operations

    schema["paths"] = filtered_paths

    schema["tags"] = [
        item
        for item in schema.get("tags", [])
        if item.get("name") == tag
    ]

    schema["info"]["title"] = f"{app.title} - {tag}"

    schema["info"]["description"] = next(
        (
            item.get("description", "")
            for item in schema["tags"]
        ),
        f"API documentation for {tag}.",
    )

    return schema