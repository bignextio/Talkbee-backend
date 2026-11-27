from fastapi import HTTPException

from app.core.localization import translate


class LocalizedHTTPException(HTTPException):
    """HTTP exception containing a translatable message key."""

    def __init__(
        self,
        status_code: int,
        message_key: str,
        headers: dict[str, str] | None = None,
        message_params: dict | None = None,
    ):
        self.message_key = message_key
        self.message_params = message_params or {}

        super().__init__(
            status_code=status_code,
            detail=translate(
                message_key,
                "en",
                **self.message_params,
            ),
            headers=headers,
        )