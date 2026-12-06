"""network_trades: accept trades between your own accounts, and nothing else."""

from typing import Any
from unittest import mock

import pytest
from log_capture import capture_logs

from bp_tools.core.api import ApiError
from bp_tools.core.config import AppConfig, UserToken
from bp_tools.core.runner import RunnerContext, discover_tools
from bp_tools.tools.network_trades import TOOL_UUID
from bp_tools.tools.network_trades import bot as nt_mod
from bp_tools.tools.network_trades.bot import NetworkTradesBot, parse_incoming
from bp_tools.tools.network_trades.models import NetworkTradesConfig

MAIN_ID, ALT_ID, OUTSIDER_ID = 22770, 24582, 999


def _trade(
    trade_id: int = 500,
    *,
    sender: tuple[int, str] = (MAIN_ID, "Swapstax"),
    receiver: tuple[int, str] = (ALT_ID, "RevoIt"),
    status: Any = "Pending",
    status_id: Any = 0,
    giving_credits: int = 0,
    requesting_credits: int = 0,
) -> dict[str, Any]:
    """A trade in the live API's shape (status string plus status_id)."""
    trade: dict[str, Any] = {
        "id": trade_id,
        "requester": {"id": sender[0], "username": sender[1]},
        "receiver": {"id": receiver[0], "username": receiver[1]},
        "status": status,
        "giving_credits": giving_credits,
        "requesting_credits": requesting_credits,
        "giving_items": [
            {"backpack_id": 1, "item": {"id": 10, "name": "Faceless Face"}},
            {"backpack_id": 2, "item": {"id": 11, "name": "Sai Sword"}},
        ],
        "requesting_items": [
            {"backpack_id": 3, "item": {"id": 11, "name": "Sai Sword"}}
        ],
    }
    if status_id is not None:
        trade["status_id"] = status_id
    return trade


def _client(user_id: int, username: str, trades: list[dict[str, Any]]) -> mock.Mock:
    client = mock.Mock()
    client.dry_run = False
    client.get_me.return_value = {"data": {"id": user_id, "username": username}}
    client.get_trades.return_value = {"data": trades, "meta": {"last_page": 1}}
    client.accept_trade.return_value = {"data": {"status_id": 1}}
    return client


def _bot(clients: dict[str, mock.Mock], usernames: list[str] | None = None):
    ctx = RunnerContext(
        config=AppConfig(users=[UserToken(n, "t-" + n) for n in clients], tools={}),
        clients=clients,
    )
    config = NetworkTradesConfig.from_dict({"usernames": usernames or list(clients)})
    bot = NetworkTradesBot(ctx=ctx, config=config, poll_interval=0)
    logs = capture_logs(bot)
    bot.initialize()
    return bot, logs


def _network(main_trades, alt_trades):
    """Config label "Revolt" is now named Swapstax on the site, like the live account."""
    return {
        "Revolt": _client(MAIN_ID, "Swapstax", main_trades),
        "RevoIt": _client(ALT_ID, "RevoIt", alt_trades),
    }


# ---- config ---------------------------------------------------------


def test_config_needs_two_accounts() -> None:
    with pytest.raises(ValueError, match="at least two"):
        NetworkTradesConfig.from_dict({"username": "Revolt"})


def test_config_rejects_duplicates() -> None:
    with pytest.raises(ValueError, match="duplicates"):
        NetworkTradesConfig.from_dict({"usernames": ["Revolt", "Revolt"]})


def test_account_without_token_is_rejected() -> None:
    clients = {"Revolt": _client(MAIN_ID, "Swapstax", [])}
    ctx = RunnerContext(
        config=AppConfig(users=[UserToken("Revolt", "t")], tools={}), clients=clients
    )
    config = NetworkTradesConfig.from_dict({"usernames": ["Revolt", "RevoIt"]})
    with pytest.raises(ValueError, match="RevoIt"):
        NetworkTradesBot(ctx=ctx, config=config)


def test_tool_is_discovered() -> None:
    assert discover_tools()[TOOL_UUID].tool_name == "network_trades"


# ---- which trades are accepted -----------------------------------------


def test_accepts_trade_between_network_accounts_once() -> None:
    trade = _trade()
    # A trade shows up in both the sender's and the receiver's list.
    clients = _network([trade], [trade])
    bot, logs = _bot(clients)

    bot.run_once()

    clients["RevoIt"].accept_trade.assert_called_once_with(500)
    clients["Revolt"].accept_trade.assert_not_called()
    assert any("Accepted trade 500 from Swapstax" in m for m in logs)


def test_works_in_both_directions() -> None:
    trade = _trade(sender=(ALT_ID, "RevoIt"), receiver=(MAIN_ID, "Swapstax"))
    clients = _network([trade], [trade])
    bot, _ = _bot(clients)

    bot.run_once()

    clients["Revolt"].accept_trade.assert_called_once_with(500)
    clients["RevoIt"].accept_trade.assert_not_called()


def test_ignores_trade_from_outsider() -> None:
    clients = _network([], [_trade(sender=(OUTSIDER_ID, "SomeoneElse"))])
    bot, _ = _bot(clients)

    bot.run_once()

    clients["RevoIt"].accept_trade.assert_not_called()


def test_ignores_outsider_using_a_network_username() -> None:
    """Matching is by user ID, so a copied or lookalike name doesn't count."""
    clients = _network([], [_trade(sender=(OUTSIDER_ID, "Revolt"))])
    bot, _ = _bot(clients)

    bot.run_once()

    clients["RevoIt"].accept_trade.assert_not_called()


def test_ignores_accounts_outside_the_list() -> None:
    """A configured token that isn't in this bot's usernames is not trusted."""
    clients = _network([], [_trade(sender=(74651, "bp-tools1"))])
    clients["bp-tools1"] = _client(74651, "bp-tools1", [])
    bot, _ = _bot(clients, usernames=["Revolt", "RevoIt"])

    bot.run_once()

    clients["RevoIt"].accept_trade.assert_not_called()
    clients["bp-tools1"].get_trades.assert_not_called()


@pytest.mark.parametrize(
    "status, status_id",
    [("Accepted", 1), ("Declined", 2), ("Cancelled", 3), (1, None), ("Done", None)],
)
def test_ignores_trades_that_are_not_pending(status, status_id) -> None:
    clients = _network([], [_trade(status=status, status_id=status_id)])
    bot, _ = _bot(clients)

    bot.run_once()

    clients["RevoIt"].accept_trade.assert_not_called()


def test_accepts_documented_numeric_status() -> None:
    clients = _network([], [_trade(status=0, status_id=None)])
    bot, _ = _bot(clients)

    bot.run_once()

    clients["RevoIt"].accept_trade.assert_called_once_with(500)


def test_ignores_malformed_trades() -> None:
    bad = [
        {"id": 1, "status_id": 0},
        {"id": 2, "status_id": 0, "requester": {"id": "x"}, "receiver": {"id": ALT_ID}},
        {"id": None, "status_id": 0, "requester": {"id": MAIN_ID}},
        "not a trade",
    ]
    clients = _network([], bad)
    bot, _ = _bot(clients)

    bot.run_once()

    clients["RevoIt"].accept_trade.assert_not_called()


def test_summary_is_from_the_receivers_side() -> None:
    trade = _trade(giving_credits=50, requesting_credits=0)

    incoming = parse_incoming(trade, "RevoIt", ALT_ID, {MAIN_ID, ALT_ID})

    assert incoming is not None
    assert incoming.describe() == (
        "trade 500 from Swapstax: RevoIt gets Faceless Face, Sai Sword, 50 credits;"
        " gives Sai Sword"
    )


# ---- reading and failures --------------------------------------------


def test_reads_every_page() -> None:
    clients = _network([], [])
    pages = {
        1: {"data": [_trade(1)], "meta": {"last_page": 2}},
        2: {"data": [_trade(2)], "meta": {"last_page": 2}},
    }
    clients["RevoIt"].get_trades.side_effect = lambda page: pages[page]
    bot, _ = _bot(clients)

    bot.run_once()

    accepted = [c.args[0] for c in clients["RevoIt"].accept_trade.call_args_list]
    assert accepted == [1, 2]


def test_failed_accept_waits_before_retrying(monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(nt_mod.time, "monotonic", lambda: clock[0])
    clients = _network([], [_trade()])
    clients["RevoIt"].accept_trade.side_effect = ApiError(
        422, "/trades/500/accept", {"error": {"code": "ITEMS_CHANGED"}}
    )
    bot, logs = _bot(clients)

    bot.run_once()
    bot.run_once()
    assert clients["RevoIt"].accept_trade.call_count == 1
    assert any("ITEMS_CHANGED" in m and "Trying again" in m for m in logs)

    clock[0] += nt_mod.RETRY_SECONDS + 1
    bot.run_once()
    assert clients["RevoIt"].accept_trade.call_count == 2


def test_read_failure_is_logged_and_other_accounts_still_checked() -> None:
    clients = _network([_trade(sender=(ALT_ID, "RevoIt"), receiver=(MAIN_ID, "S"))], [])
    clients["RevoIt"].get_trades.side_effect = ApiError(500, "/trades", "boom")
    bot, logs = _bot(clients)

    bot.run_once()

    clients["Revolt"].accept_trade.assert_called_once_with(500)
    assert any("boom" in m for m in logs)


def test_does_nothing_until_accounts_are_looked_up() -> None:
    clients = _network([], [_trade()])
    clients["Revolt"].get_me.side_effect = [ApiError(503, "/me", "down"), mock.DEFAULT]
    bot, _ = _bot(clients)
    assert "Revolt" not in bot._user_ids

    # The next poll retries the lookup, then accepts.
    bot.run_once()

    assert bot._user_ids == {"Revolt": MAIN_ID, "RevoIt": ALT_ID}
    clients["RevoIt"].accept_trade.assert_called_once_with(500)


def test_no_accepts_while_only_one_account_is_known() -> None:
    clients = _network([], [_trade()])
    clients["Revolt"].get_me.side_effect = ApiError(503, "/me", "down")
    bot, _ = _bot(clients)

    bot.run_once()

    clients["RevoIt"].get_trades.assert_not_called()
    clients["RevoIt"].accept_trade.assert_not_called()


def test_dry_run_reports_without_repeating() -> None:
    clients = _network([], [_trade()])
    clients["RevoIt"].dry_run = True
    bot, logs = _bot(clients)

    bot.run_once()
    bot.run_once()

    assert clients["RevoIt"].accept_trade.call_count == 1
    assert sum("Would accept trade 500" in m for m in logs) == 1
