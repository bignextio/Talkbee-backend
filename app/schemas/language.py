from pydantic import BaseModel, ConfigDict, Field


class LanguageOption(BaseModel):
    code: str = Field(description="Language code, for example `ml`.")
    name: str = Field(description="English name of the language.")
    native_name: str = Field(description="Name of the language in its own script.")


class LanguageListResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "Languages retrieved successfully",
        "data": [{"code": "en", "name": "English", "native_name": "English"},
                 {"code": "ml", "name": "Malayalam", "native_name": "മലയാളം"}],
    }]})

    success: bool = True
    message: str
    data: list[LanguageOption]


class UpdateUserLanguagesRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"languages": ["en", "ml"]}]})

    languages: list[str] = Field(
        max_length=20,
        description=(
            "Complete list of language codes the user speaks; replaces the current "
            "selection. At least one is required; each must be an active code from "
            "GET /api/v1/languages. "
            "Codes are case-insensitive and duplicates are ignored."
        ),
    )


class UserLanguagesData(BaseModel):
    languages: list[str] = Field(description="Selected language codes, in the order chosen.")
    has_selected_languages: bool = Field(
        description="False until the user has selected at least one language; "
                    "clients can use this to show the language selection screen after login."
    )


class UserLanguagesResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "success": True, "message": "Your languages updated successfully",
        "data": {"languages": ["en", "ml"], "has_selected_languages": True},
    }]})

    success: bool = True
    message: str
    data: UserLanguagesData
