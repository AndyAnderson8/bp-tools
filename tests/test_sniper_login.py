"""Sniper web login: a failed login is retried later instead of giving up."""

from typing import Any
from unittest import mock

import pytest
from log_capture import capture_logs

from bp_tools.core.config import AppConfig, UserToken
from bp_tools.core.runner import RunnerContext
from bp_tools.tools.item_sniper import bot as botmod
from bp_tools.tools.item_sniper.models import ItemSniperConfig
from bp_tools.tools.item_sniper.web_session import PinRequired, WebRateLimited


class FlakyWeb:
    """WebSession stand-in that raises the queued errors, then logs in."""

    errors: list[Exception] = []
    logins = 0

    def __init__(self, *_a: Any, **_k: Any) -> None:
        FlakyWeb.logins += 1
        if FlakyWeb.errors:
            raise FlakyWeb.errors.pop(0)

    def ensure_fresh_session(self) -> None:
        pass


@pytest.fixture()
def sniper(monkeypatch: pytest.MonkeyPatch):
    clock = [1000.0]
    monkeypatch.setattr(botmod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(botmod, "WebSession", FlakyWeb)
    FlakyWeb.errors, FlakyWeb.logins = [], 0
    client = mock.Mock()
    client.get_me.return_value = {"data": {"wallets": {"credits": 0, "bits": 0}}}
    ctx = RunnerContext(
        config=AppConfig(users=[UserToken("Revolt", "t", "pw")], tools={}),
        clients={"Revolt": client},
    )
    cfg = ItemSniperConfig.from_dict({"users": [{"username": "Revolt"}]})
    bot = botmod.ItemSniperBot(ctx=ctx, config=cfg, poll_interval=0)
    logs = capture_logs(bot)
    return bot, clock, logs


def test_rate_limited_startup_login_is_retried_after_the_wait(sniper) -> None:
    bot, clock, logs = sniper
    FlakyWeb.errors = [WebRateLimited("429.", retry_after=30)]

    bot._login_web_sessions()
    assert "Revolt" not in bot._web_sessions
    assert any("LOGIN FAILED" in m and "Trying again in 120s" in m for m in logs)

    clock[0] += 60
    bot._retry_logins()
    assert FlakyWeb.logins == 1  # still waiting

    clock[0] += 61
    bot._retry_logins()
    assert "Revolt" in bot._web_sessions
    assert bot._login_retries == {}
    assert any(m == "[Revolt] LOGIN OK" for m in logs)


def test_wait_doubles_and_respects_a_longer_retry_after(sniper) -> None:
    bot, clock, _ = sniper
    FlakyWeb.errors = [
        RuntimeError("down"),
        RuntimeError("down"),
        WebRateLimited("429.", retry_after=5000),
    ]

    bot._login_web_sessions()
    first = bot._login_retries["Revolt"][0] - clock[0]
    clock[0] += first
    bot._retry_logins()
    second = bot._login_retries["Revolt"][0] - clock[0]
    clock[0] += second
    bot._retry_logins()
    third = bot._login_retries["Revolt"][0] - clock[0]

    assert (first, second, third) == (120, 240, 5000)


def test_wait_is_capped(sniper) -> None:
    bot, clock, _ = sniper
    FlakyWeb.errors = [RuntimeError("down")] * 10

    bot._login_web_sessions()
    for _ in range(8):
        clock[0] = bot._login_retries["Revolt"][0]
        bot._retry_logins()

    assert bot._login_retries["Revolt"][0] - clock[0] == 900


def test_update_retries_due_logins(sniper) -> None:
    bot, clock, _ = sniper
    FlakyWeb.errors = [RuntimeError("down")]
    bot._login_web_sessions()
    clock[0] += 121
    bot._ctx.clients["Revolt"].browse_items.return_value = {"data": []}

    bot.update()

    assert "Revolt" in bot._web_sessions


def test_pin_request_is_not_retried_as_a_failure(sniper) -> None:
    bot, clock, _ = sniper
    FlakyWeb.errors = [PinRequired("PIN emailed")]

    bot._login_web_sessions()
    clock[0] += 10_000
    bot._retry_logins()

    assert "Revolt" in bot._pending_pins
    assert bot._login_retries == {}
    assert FlakyWeb.logins == 1
