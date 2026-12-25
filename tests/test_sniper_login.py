"""Sniper web login: a failed login is retried later instead of giving up."""

from typing import Any
from unittest import mock

import pytest
from log_capture import capture_logs

from bp_tools.core.config import AppConfig, UserToken
from bp_tools.core import web_login
from bp_tools.core.runner import RunnerContext
from bp_tools.tools.item_sniper import bot as botmod
from bp_tools.tools.item_sniper.models import ItemSniperConfig
from bp_tools.core.web_session import PinRequired, WebRateLimited


class FlakyWeb:
    """WebSession stand-in that raises the queued errors, then logs in."""

    errors: list[Exception] = []
    logins = 0
    login_names: list[str] = []

    def __init__(self, *_a: Any, **kwargs: Any) -> None:
        FlakyWeb.logins += 1
        FlakyWeb.login_names.append(kwargs["login_name"])
        if FlakyWeb.errors:
            raise FlakyWeb.errors.pop(0)

    def ensure_fresh_session(self) -> None:
        pass


@pytest.fixture()
def sniper(monkeypatch: pytest.MonkeyPatch):
    clock = [1000.0]
    monkeypatch.setattr(botmod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(web_login, "WebSession", FlakyWeb)
    FlakyWeb.errors, FlakyWeb.logins, FlakyWeb.login_names = [], 0, []
    client = mock.Mock()
    # The account behind the "Revolt" token was renamed on the site.
    client.get_me.return_value = {
        "data": {"username": "Swapstax", "wallets": {"credits": 0, "bits": 0}}
    }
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

    bot._login_web_sessions(["Revolt"])
    assert "Revolt" not in bot._web_logins.sessions
    assert any("LOGIN FAILED" in m and "Trying again in 120s" in m for m in logs)

    clock[0] += 60
    bot._retry_logins()
    assert FlakyWeb.logins == 1  # still waiting

    clock[0] += 61
    bot._retry_logins()
    assert "Revolt" in bot._web_logins.sessions
    assert bot._web_logins.retries == {}
    assert any(m == "[Revolt] LOGIN OK as Swapstax" for m in logs)


def test_wait_doubles_and_respects_a_longer_retry_after(sniper) -> None:
    bot, clock, _ = sniper
    FlakyWeb.errors = [
        RuntimeError("down"),
        RuntimeError("down"),
        WebRateLimited("429.", retry_after=5000),
    ]

    bot._login_web_sessions(["Revolt"])
    first = bot._web_logins.retries["Revolt"][0] - clock[0]
    clock[0] += first
    bot._retry_logins()
    second = bot._web_logins.retries["Revolt"][0] - clock[0]
    clock[0] += second
    bot._retry_logins()
    third = bot._web_logins.retries["Revolt"][0] - clock[0]

    assert (first, second, third) == (120, 240, 5000)


def test_wait_is_capped(sniper) -> None:
    bot, clock, _ = sniper
    FlakyWeb.errors = [RuntimeError("down")] * 10

    bot._login_web_sessions(["Revolt"])
    for _ in range(8):
        clock[0] = bot._web_logins.retries["Revolt"][0]
        bot._retry_logins()

    assert bot._web_logins.retries["Revolt"][0] - clock[0] == 900


def test_update_retries_due_logins(sniper) -> None:
    bot, clock, _ = sniper
    FlakyWeb.errors = [RuntimeError("down")]
    bot._login_web_sessions(["Revolt"])
    clock[0] += 121
    bot._ctx.clients["Revolt"].browse_items.return_value = {"data": []}

    bot.update()

    assert "Revolt" in bot._web_logins.sessions


def test_pin_request_is_not_retried_as_a_failure(sniper) -> None:
    bot, clock, _ = sniper
    FlakyWeb.errors = [PinRequired("PIN emailed")]

    bot._login_web_sessions(["Revolt"])
    clock[0] += 10_000
    bot._retry_logins()

    assert "Revolt" in bot._web_logins.pending_pins
    assert bot._web_logins.retries == {}
    assert FlakyWeb.logins == 1


def test_logs_in_with_the_current_site_name(sniper) -> None:
    bot, _, _ = sniper

    bot._login_web_sessions(["Revolt"])

    assert FlakyWeb.login_names == ["Swapstax"]
    assert "Revolt" in bot._web_logins.sessions  # still keyed by the config label


def test_name_lookup_failure_is_retried_without_trying_to_log_in(sniper) -> None:
    bot, clock, _ = sniper
    me = bot._ctx.clients["Revolt"].get_me
    me.side_effect = [RuntimeError("API down"), mock.DEFAULT]

    bot._login_web_sessions(["Revolt"])
    assert FlakyWeb.logins == 0
    assert "Revolt" in bot._web_logins.retries

    clock[0] += 121
    bot._retry_logins()
    assert "Revolt" in bot._web_logins.sessions


def test_rejected_password_is_not_retried(sniper) -> None:
    bot, clock, logs = sniper
    FlakyWeb.errors = [ConnectionRefusedError("Web login failed.")]

    bot._login_web_sessions(["Revolt"])
    clock[0] += 10_000
    bot._retry_logins()

    assert FlakyWeb.logins == 1
    assert bot._web_logins.retries == {}
    assert any("password in config.yaml" in m for m in logs)


def test_pin_login_uses_the_site_name_too(sniper, tmp_path) -> None:
    bot, _, logs = sniper
    pin_file = tmp_path / "Revolt.pin"
    pin_file.write_text("123456")
    bot._web_logins.pending_pins["Revolt"] = pin_file

    bot._check_pins()

    assert FlakyWeb.login_names == ["Swapstax"]
    assert any("LOGIN OK as Swapstax (PIN accepted)" in m for m in logs)


def test_bots_on_one_account_share_a_single_login(sniper) -> None:
    bot, _, _ = sniper
    other = botmod.ItemSniperBot(ctx=bot._ctx, config=bot.config, poll_interval=0)

    bot._login_web_sessions(["Revolt"])
    other._login_web_sessions(["Revolt"])

    assert FlakyWeb.logins == 1
    assert other._web_logins.sessions["Revolt"] is bot._web_logins.sessions["Revolt"]
