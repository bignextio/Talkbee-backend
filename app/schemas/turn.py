"""Response models for Cloudflare TURN credentials."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

_EXAMPLE = {
    "iceServers": [
        {"urls": ["stun:stun.cloudflare.com:3478", "stun:stun.cloudflare.com:443"]},
        {
            "urls": [
                "turn:turn.cloudflare.com:3478?transport=udp",
                "turn:turn.cloudflare.com:3478?transport=tcp",
                "turns:turn.cloudflare.com:5349?transport=tcp",
                "turn:turn.cloudflare.com:443?transport=udp",
                "turn:turn.cloudflare.com:80?transport=tcp",
                "turns:turn.cloudflare.com:443?transport=tcp",
            ],
            "username": "TEMPORARY_USERNAME",
            "credential": "TEMPORARY_PASSWORD",
        },
    ],
    "ttl": 86400,
}


class IceServer(BaseModel):
    urls: list[str] = Field(description="STUN/TURN URLs exactly as issued by Cloudflare.")
    username: str | None = Field(default=None, description="Temporary TURN username (TURN entries only).")
    credential: str | None = Field(default=None, description="Temporary TURN password (TURN entries only).")


class TurnCredentialsData(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    ice_servers: list[IceServer] = Field(
        alias="iceServers",
        description="Pass as RTCConfiguration.iceServers.",
    )
    ttl: int = Field(description="Seconds until the credentials expire.")


class TurnCredentialsResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": _EXAMPLE}]})

    success: Literal[True] = True
    data: TurnCredentialsData


class TurnErrorResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"detail": "Calling relay is temporarily unavailable. Please try again later."}]})
    detail: str
