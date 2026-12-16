import os
import time
import re

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from redis import Redis
from sqlalchemy.engine import make_url

from app.core.config import settings

from app.services.email_service import (
    EmailService,
    EmailDeliveryError,
)

from app.services.account_deletion_otp_security import (
    OTP_TTL_SECONDS,
    OTP_RESEND_SECONDS,
    OTP_MAX_ATTEMPTS,
    OTP_MAX_SENDS_PER_HOUR,
    OTP_RATE_LIMIT_WINDOW_SECONDS,
    AUTHORIZATION_TTL_SECONDS,
    generate_challenge_id,
    generate_authorization_token,
    hash_authorization_token,
    hash_otp,
)

from app.services.account_deletion_otp_store import (
    AccountDeletionOTPStore,
    OTPStorageUnavailableError,
    OTPRateLimitError,
    InvalidDeletionOTPError,
    InvalidDeletionAuthorizationError,
    account_keys,
)

from app.services.account_deletion_otp_service import (
    AccountDeletionOTPService,
    DeletionEmailMismatchError,
    account_binding,
)


pytestmark = pytest.mark.skipif(
    os.getenv("RUN_ACCOUNT_DELETION_OTP_REDIS_TESTS") != "1",
    reason="Explicit local Redis integration test opt-in required.",
)

TEST_REDIS_URL = "redis://127.0.0.1:6380/0"

TEST_SECRET = b"x" * 32
TEST_OTP = "012345"
WRONG_OTP = "999999"


@pytest.fixture
def env():
    url = make_url(settings.database_url)

    assert url.host in ("localhost", "127.0.0.1")
    assert url.port == 5432
    assert url.database == "talkbee_account_deletion_test"

    assert not settings.SMTP_ENABLED
    assert not settings.RESEND_ENABLED
    assert not settings.ACCOUNT_DELETION_EMAIL_ENABLED
    assert not settings.ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED

    client = Redis.from_url(
        TEST_REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=3,
        socket_timeout=3,
    )

    owned_keys = []

    try:
        assert client.ping() is True

        def new_user():
            user = SimpleNamespace(
                id=uuid4(),
                email="otp-test@example.com",
                preferred_language="en",
                is_active=True,
                is_deletion_requested=False,
                deleted_at=None,
                suspended_until=None,
                tokens_invalidated_at=None,
            )

            keys = account_keys(user.id)

            assert client.exists(*keys) == 0

            owned_keys.extend(keys)

            return user

        store = AccountDeletionOTPStore(client)

        email_service = Mock(spec=EmailService)

        service = AccountDeletionOTPService(
            store=store,
            secret=TEST_SECRET,
            email_service=email_service,
        )

        yield SimpleNamespace(
            client=client,
            store=store,
            service=service,
            email_service=email_service,
            new_user=new_user,
            user=new_user(),
        )

    finally:
        try:
            if owned_keys:
                client.delete(*owned_keys)
        finally:
            client.close()


def issue_challenge(env, user=None, activate=True):
    user = user or env.user

    challenge_id = generate_challenge_id()

    binding = account_binding(user)

    digest = hash_otp(
        secret=TEST_SECRET,
        account_binding=binding,
        challenge_id=challenge_id,
        otp=TEST_OTP,
    )

    env.store.issue(
        user_id=user.id,
        challenge_id=challenge_id,
        binding=binding,
        digest=digest,
    )

    if activate:
        env.store.activate(
            user.id,
            challenge_id,
        )

    return challenge_id


def authorize(env, user=None):
    user = user or env.user

    issue_challenge(env, user)

    return env.service.verify_otp(
        user=user,
        otp=TEST_OTP,
    )


def consume(env, token, user=None):
    env.service.consume_authorization(
        user=user or env.user,
        authorization_token=token,
    )


def wait_until_expired(client, key):
    # Shorten only this test account's key lifetime.
    assert client.pexpire(key, 100)

    deadline = time.monotonic() + 3

    while client.exists(key):
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_01_challenge_created_with_correct_ttls(env):
    challenge_id = issue_challenge(
        env,
        activate=False,
    )

    challenge, resend, rate, authorization = account_keys(
        env.user.id
    )

    stored = env.client.hgetall(challenge)

    assert stored["challenge_id"] == challenge_id
    assert stored["state"] == "pending"
    assert stored["attempts"] == "0"

    assert 0 < env.client.ttl(challenge) <= OTP_TTL_SECONDS
    assert 0 < env.client.ttl(resend) <= OTP_RESEND_SECONDS

    assert (
        0 < env.client.ttl(rate)
        <= OTP_RATE_LIMIT_WINDOW_SECONDS
    )

    assert env.client.get(rate) == "1"
    assert env.client.exists(authorization) == 0

    assert stored["digest"] == hash_otp(
        secret=TEST_SECRET,
        account_binding=account_binding(env.user),
        challenge_id=challenge_id,
        otp=TEST_OTP,
    )

    assert TEST_OTP not in stored.values()
    assert env.user.email not in stored.values()


def test_02_pending_challenge_cannot_be_verified(env):
    issue_challenge(env, activate=False)

    with pytest.raises(InvalidDeletionOTPError):
        env.service.verify_otp(
            user=env.user,
            otp=TEST_OTP,
        )


def test_03_activation_enables_verification(env):
    challenge_id = issue_challenge(
        env,
        activate=False,
    )

    env.store.activate(
        env.user.id,
        challenge_id,
    )

    challenge = account_keys(env.user.id)[0]

    assert env.client.hget(
        challenge,
        "state",
    ) == "active"

    token = env.service.verify_otp(
        user=env.user,
        otp=TEST_OTP,
    )

    assert len(token) == 43


def test_04_resend_cooldown_enforced(env):
    issue_challenge(env)

    with pytest.raises(OTPRateLimitError) as exc:
        issue_challenge(env)

    assert (
        0 < exc.value.retry_after_seconds
        <= OTP_RESEND_SECONDS
    )

    rate = account_keys(env.user.id)[2]

    assert env.client.get(rate) == "1"


def test_05_hourly_send_limit_enforced(env):
    _, resend, rate, _ = account_keys(env.user.id)

    for _ in range(OTP_MAX_SENDS_PER_HOUR):
        issue_challenge(env)

        # Simulate elapsed resend cooldown.
        env.client.delete(resend)

    assert env.client.get(rate) == str(
        OTP_MAX_SENDS_PER_HOUR
    )

    with pytest.raises(OTPRateLimitError) as exc:
        issue_challenge(env)

    assert (
        0 < exc.value.retry_after_seconds
        <= OTP_RATE_LIMIT_WINDOW_SECONDS
    )


def test_06_incorrect_otp_increments_attempts(env):
    issue_challenge(env)

    challenge = account_keys(env.user.id)[0]

    with pytest.raises(InvalidDeletionOTPError):
        env.service.verify_otp(
            user=env.user,
            otp=WRONG_OTP,
        )

    assert env.client.hget(
        challenge,
        "attempts",
    ) == "1"


def test_07_five_incorrect_attempts_destroy_challenge(env):
    issue_challenge(env)

    challenge = account_keys(env.user.id)[0]

    for _ in range(OTP_MAX_ATTEMPTS):
        with pytest.raises(InvalidDeletionOTPError):
            env.service.verify_otp(
                user=env.user,
                otp=WRONG_OTP,
            )

    assert env.client.exists(challenge) == 0

    with pytest.raises(InvalidDeletionOTPError):
        env.service.verify_otp(
            user=env.user,
            otp=TEST_OTP,
        )


def test_08_expired_otp_rejected(env):
    issue_challenge(env)

    challenge = account_keys(env.user.id)[0]

    wait_until_expired(
        env.client,
        challenge,
    )

    with pytest.raises(InvalidDeletionOTPError):
        env.service.verify_otp(
            user=env.user,
            otp=TEST_OTP,
        )


def test_09_successful_verification_stores_token_hash(env):
    token = authorize(env)

    challenge, _, _, authorization = account_keys(
        env.user.id
    )

    assert len(token) == 43

    assert env.client.exists(challenge) == 0

    stored = env.client.get(authorization)

    assert stored == (
        account_binding(env.user)
        + ":"
        + hash_authorization_token(token)
    )

    assert token not in stored

    assert (
        0 < env.client.ttl(authorization)
        <= AUTHORIZATION_TTL_SECONDS
    )


def test_10_verified_otp_cannot_be_replayed(env):
    authorize(env)

    with pytest.raises(InvalidDeletionOTPError):
        env.service.verify_otp(
            user=env.user,
            otp=TEST_OTP,
        )


def test_11_authorization_is_single_use(env):
    token = authorize(env)

    consume(env, token)

    authorization = account_keys(env.user.id)[3]

    assert env.client.exists(authorization) == 0

    with pytest.raises(InvalidDeletionAuthorizationError):
        consume(env, token)


def test_12_expired_authorization_rejected(env):
    token = authorize(env)

    authorization = account_keys(env.user.id)[3]

    wait_until_expired(
        env.client,
        authorization,
    )

    with pytest.raises(InvalidDeletionAuthorizationError):
        consume(env, token)


def test_13_wrong_authorization_rejected(env):
    token = authorize(env)

    wrong_token = generate_authorization_token()

    assert wrong_token != token

    with pytest.raises(InvalidDeletionAuthorizationError):
        consume(env, wrong_token)

    # Invalid submissions must not consume the valid token.
    consume(env, token)


def test_14_cross_account_authorization_rejected(env):
    token = authorize(env)

    other_user = env.new_user()

    with pytest.raises(InvalidDeletionAuthorizationError):
        consume(env, token, other_user)

    consume(env, token)


def test_15_resend_invalidates_previous_authorization(env):
    token = authorize(env)

    resend = account_keys(env.user.id)[1]

    env.client.delete(resend)

    issue_challenge(env)

    with pytest.raises(InvalidDeletionAuthorizationError):
        consume(env, token)

    new_token = env.service.verify_otp(
        user=env.user,
        otp=TEST_OTP,
    )

    consume(env, new_token)


def test_16_email_change_invalidates_authorization(env):
    token = authorize(env)

    env.user.email = "changed@example.com"

    with pytest.raises(InvalidDeletionAuthorizationError):
        consume(env, token)


def test_17_token_cutoff_change_invalidates_authorization(env):
    token = authorize(env)

    env.user.tokens_invalidated_at = datetime.now(
        timezone.utc
    )

    with pytest.raises(InvalidDeletionAuthorizationError):
        consume(env, token)


def test_18_concurrent_verification_only_one_succeeds(env):
    issue_challenge(env)

    workers = 8

    barrier = Barrier(workers, timeout=10)

    def verify():
        barrier.wait()

        try:
            return env.service.verify_otp(
                user=env.user,
                otp=TEST_OTP,
            )
        except InvalidDeletionOTPError:
            return None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(verify)
            for _ in range(workers)
        ]

        results = [
            future.result(timeout=15)
            for future in futures
        ]

    successful = [
        token for token in results
        if token is not None
    ]

    assert len(successful) == 1

    consume(env, successful[0])


def test_19_concurrent_consumption_only_one_succeeds(env):
    token = authorize(env)

    workers = 8

    barrier = Barrier(workers, timeout=10)

    def attempt():
        barrier.wait()

        try:
            consume(env, token)
            return True
        except InvalidDeletionAuthorizationError:
            return False

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(attempt)
            for _ in range(workers)
        ]

        results = [
            future.result(timeout=15)
            for future in futures
        ]

    assert results.count(True) == 1
    assert results.count(False) == workers - 1


def test_20_failed_email_delivery_discards_challenge(env):
    env.email_service.send_email.side_effect = (
        EmailDeliveryError("Simulated delivery failure.")
    )

    with pytest.raises(EmailDeliveryError):
        env.service.send_otp(
            user=env.user,
            submitted_email=env.user.email,
        )

    challenge, resend, rate, authorization = account_keys(
        env.user.id
    )

    assert env.client.exists(challenge) == 0
    assert env.client.exists(authorization) == 0

    # Failed delivery still counts toward rate limits.
    assert env.client.exists(resend) == 1
    assert env.client.get(rate) == "1"


def test_21_successful_mock_email_activates_challenge(env):
    remaining = env.service.send_otp(
        user=env.user,
        submitted_email=env.user.email,
    )
    assert 0 < remaining <= 300000

    env.email_service.send_email.assert_called_once()

    kwargs = (
        env.email_service.send_email.call_args.kwargs
    )

    assert kwargs["recipient"] == env.user.email

    match = re.search(
        r"(?<![0-9])[0-9]{6}(?![0-9])",
        kwargs["body"],
    )

    assert match is not None

    otp = match.group(0)
    assert otp in kwargs["html_body"]

    challenge = account_keys(env.user.id)[0]

    assert env.client.hget(
        challenge,
        "state",
    ) == "active"

    token = env.service.verify_otp(
        user=env.user,
        otp=otp,
    )

    consume(env, token)


def test_22_wrong_email_does_not_create_redis_keys(env):
    with pytest.raises(DeletionEmailMismatchError):
        env.service.send_otp(
            user=env.user,
            submitted_email="different@example.com",
        )

    env.email_service.send_email.assert_not_called()

    assert env.client.exists(
        *account_keys(env.user.id)
    ) == 0


def test_23_discard_cannot_remove_newer_challenge(env):
    first_id = issue_challenge(env)

    resend = account_keys(env.user.id)[1]

    env.client.delete(resend)

    second_id = issue_challenge(env)

    assert first_id != second_id

    env.store.discard(
        env.user.id,
        first_id,
    )

    assert env.store.get_challenge_id(
        env.user.id
    ) == second_id


def test_24_redis_failure_blocks_authorization(env):
    token = authorize(env)

    unavailable_client = Mock(spec=Redis)

    unavailable_client.eval.side_effect = (
        ConnectionError("Simulated Redis connection failure.")
    )

    unavailable_store = AccountDeletionOTPStore(
        unavailable_client
    )

    unavailable_service = AccountDeletionOTPService(
        store=unavailable_store,
        secret=TEST_SECRET,
        email_service=env.email_service,
    )

    with pytest.raises(OTPStorageUnavailableError):
        unavailable_service.consume_authorization(
            user=env.user,
            authorization_token=token,
        )

    # The simulated failure must not consume the real token.
    consume(env, token)
