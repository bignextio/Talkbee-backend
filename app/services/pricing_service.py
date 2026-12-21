"""Global call pricing and the host's rupee share of each billed minute.

Prices come from settings only: hosts can no longer set their own rates.
Money is kept in integer paise (1 rupee = 100 paise) so nothing is rounded
until it is displayed.
"""

from decimal import Decimal
from typing import Any

from app.core.config import Settings, settings

PAISE_PER_RUPEE = 100


def call_rate(call_type: str, config: Settings = settings) -> int:
    """Coins per minute for an audio or video call."""

    if call_type == "audio":
        return config.CALL_AUDIO_COINS_PER_MINUTE
    if call_type == "video":
        return config.CALL_VIDEO_COINS_PER_MINUTE
    raise ValueError(f"Unknown call type: {call_type!r}")


def coins_to_paise(coins: int, config: Settings = settings) -> int:
    return coins * config.COIN_VALUE_PAISE


def host_share(coins_per_minute: int, config: Settings = settings) -> dict[str, int]:
    """Split one billed minute between host and platform.

    Coins keep the existing ledger columns working; paise is the exact host
    amount in rupees used for earnings and payouts.
    """

    percent = config.HOST_EARNINGS_PERCENT
    host_coins = coins_per_minute * percent // 100
    host_paise = coins_to_paise(coins_per_minute, config) * percent // 100
    return {
        "host_coins": host_coins,
        "platform_coins": coins_per_minute - host_coins,
        "host_paise": host_paise,
    }


def paise_to_rupees(paise: int) -> Decimal:
    return (Decimal(paise) / PAISE_PER_RUPEE).quantize(Decimal("0.01"))


def pricing_summary(config: Settings = settings) -> dict[str, Any]:
    return {
        "currency": "INR",
        "coin_value_inr": paise_to_rupees(config.COIN_VALUE_PAISE),
        "audio_coins_per_minute": config.CALL_AUDIO_COINS_PER_MINUTE,
        "video_coins_per_minute": config.CALL_VIDEO_COINS_PER_MINUTE,
        "audio_inr_per_minute": paise_to_rupees(coins_to_paise(config.CALL_AUDIO_COINS_PER_MINUTE, config)),
        "video_inr_per_minute": paise_to_rupees(coins_to_paise(config.CALL_VIDEO_COINS_PER_MINUTE, config)),
    }


def host_rates(config: Settings = settings) -> dict[str, Any]:
    """What a host earns per minute, for host-facing screens."""

    audio = host_share(config.CALL_AUDIO_COINS_PER_MINUTE, config)["host_paise"]
    video = host_share(config.CALL_VIDEO_COINS_PER_MINUTE, config)["host_paise"]
    return {
        "host_earnings_percent": config.HOST_EARNINGS_PERCENT,
        "audio_host_inr_per_minute": paise_to_rupees(audio),
        "video_host_inr_per_minute": paise_to_rupees(video),
        "earnings_hold_days": config.HOST_EARNINGS_HOLD_DAYS,
    }
