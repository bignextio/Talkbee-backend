from pydantic import BaseModel, ConfigDict, Field


class RefreshTokenRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"refresh_token": "<refresh_token>"}]})
    refresh_token: str = Field(min_length=1, description="Refresh token previously returned by Google sign-in or the refresh endpoint.")


class RefreshTokenResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"access_token": "<access_token>", "refresh_token": "<replacement_refresh_token>", "token_type": "bearer"}]})
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
