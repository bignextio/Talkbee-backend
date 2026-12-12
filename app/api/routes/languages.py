"""Language catalog and the authenticated user's spoken-language selection."""

import logging

from fastapi import APIRouter, Depends, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.core.languages import (
    active_language_codes,
    list_active_languages,
    normalize_language_codes,
)
from app.core.localization import get_request_language, translate
from app.models.user import User
from app.schemas.language import (
    LanguageListResponse,
    UpdateUserLanguagesRequest,
    UserLanguagesResponse,
)


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["Languages"])


def _languages_response(user: User, message: str) -> UserLanguagesResponse:
    languages = list(user.languages or [])
    return UserLanguagesResponse(
        message=message,
        data={"languages": languages, "has_selected_languages": bool(languages)},
    )


@router.get(
    "/languages",
    response_model=LanguageListResponse,
    summary="List Selectable Languages",
    description=(
        "Returns the active languages from the `languages` table, in display order. "
        "No authentication required."
    ),
)
def list_languages(
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
) -> LanguageListResponse:
    return LanguageListResponse(
        message=translate("languages.list_success", language),
        data=[
            {"code": row.code, "name": row.name, "native_name": row.native_name}
            for row in list_active_languages(db)
        ],
    )


@router.get(
    "/users/me/languages",
    response_model=UserLanguagesResponse,
    summary="Get My Languages",
    description=(
        "Returns the languages selected by the authenticated user. "
        "`has_selected_languages` is false for users who have not chosen yet."
    ),
    responses={401: {"description": "Missing, invalid, or expired Bearer access token."}},
)
def get_my_languages(
    current_user: User = Depends(get_current_user),
    language: str = Depends(get_request_language),
) -> UserLanguagesResponse:
    return _languages_response(current_user, translate("languages.retrieved_success", language))


@router.put(
    "/users/me/languages",
    response_model=UserLanguagesResponse,
    summary="Set My Languages",
    description=(
        "Replaces the authenticated user's selected languages. Use it for the first "
        "selection after login and for later changes in settings. "
        "Request body: `languages`, a list of one or more supported codes."
    ),
    responses={
        401: {"description": "Missing, invalid, or expired Bearer access token."},
        422: {"description": "No language selected, an unsupported code, or an invalid body."},
        500: {"description": "The selection could not be saved."},
    },
)
def update_my_languages(
    payload: UpdateUserLanguagesRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
) -> UserLanguagesResponse:
    codes = normalize_language_codes(payload.languages)

    if not codes:
        raise LocalizedHTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            message_key="languages.selection_required",
        )

    if active_language_codes(db, codes) != set(codes):
        raise LocalizedHTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            message_key="languages.unsupported",
        )

    try:
        current_user.languages = codes
        db.add(current_user)
        db.commit()
        db.refresh(current_user)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.exception("Failed to update languages user_id=%s", current_user.id)
        raise LocalizedHTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            message_key="common.internal_error",
        ) from exc

    return _languages_response(current_user, translate("languages.updated_success", language))
