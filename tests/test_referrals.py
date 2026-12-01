"""Referral input and link contract checks without database writes."""
import pytest
from pydantic import ValidationError

from app.api.routes.auth import GoogleLoginRequest
from app.core.config import settings
from app.schemas.referral import ReferralCodeRequest
from app.services.referral_service import referral_link


def test_referral_codes_normalize_before_validation():
    assert ReferralCodeRequest(referral_code=" a1b2c3d4e5 ").referral_code == "A1B2C3D4E5"
    assert GoogleLoginRequest(id_token="test", referral_code=" a1b2c3d4e5 ").referral_code == "A1B2C3D4E5"


@pytest.mark.parametrize("code", ["", "bad", "a" * 11, "A!23456789", None, 123])
def test_referral_input_rejects_malformed_codes(code):
    with pytest.raises(ValidationError):
        ReferralCodeRequest(referral_code=code)


def test_claim_cannot_supply_owner_rewards_or_qualification():
    with pytest.raises(ValidationError):
        ReferralCodeRequest(referral_code="A1B2C3D4E5", user_id="someone-else", coins=999, status="rewarded")


def test_signup_rejects_malformed_referral_before_registration():
    with pytest.raises(ValidationError):
        GoogleLoginRequest(id_token="test", referral_code="bad")


def test_referral_link_respects_configured_base_and_existing_query(monkeypatch):
    monkeypatch.setattr(settings, "REFERRAL_LINK_BASE_URL", "https://example.test/join?source=app")
    assert referral_link("A1B2C3D4E5") == "https://example.test/join?source=app&referral_code=A1B2C3D4E5"
