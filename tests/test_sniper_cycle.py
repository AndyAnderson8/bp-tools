"""ItemSniperBot cycle: update() polling and execute() purchasing, offline."""

from typing import Any
from unittest import mock

import pytest
from log_capture import capture_logs

from bp_tools.core.config import AppConfig, UserToken
from bp_tools.core import web_login
from bp_tools.core.runner import RunnerContext
from bp_tools.tools.item_sniper import bot as botmod
from bp_tools.tools.item_sniper.models import ItemSniperConfig


def _raw(item_id: int, **fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": item_id,
        "name": f"Item {item_id}",
        "slug": "s",
        "type": 1,
        "image": "",
        "credits": 10,
        "bits": 0,
        "rare": True,
        "on_sale": True,
        "stock": 5,
        "remaining_stock": 5,
        "creator": {"id": 1},
        "created_at": "",
    }
    base.update(fields)
    return base


class RecordingWeb:
    bought: list[int] = []
    currencies: list[str] = []

    def __init__(self, *_a: Any, **_k: Any) -> None:
        pass

    def buy_item(self, item_id: int, currency: str = "credits") -> dict[str, Any]:
        RecordingWeb.bought.append(item_id)
        RecordingWeb.currencies.append(currency)
        return {"success": True, "message": "ok"}


@pytest.fixture()
def bot(monkeypatch: pytest.MonkeyPatch):
    RecordingWeb.bought = []
    RecordingWeb.currencies = []
    monkeypatch.setattr(web_login, "WebSession", RecordingWeb)
    monkeypatch.setattr(
        botmod.time, "sleep", lambda _s: None
    )  # skip role-restriction wait
    client = mock.Mock()
    client.get_me.return_value = {
        "data": {"username": "Revolt", "wallets": {"credits": 1000, "bits": 0}}
    }
    client.get_inventory.return_value = {"data": [], "meta": {"last_page": 1}}
    client.browse_items.return_value = {"data": []}
    ctx = RunnerContext(
        config=AppConfig(users=[UserToken("Revolt", "t", "pw")], tools={}),
        clients={"Revolt": client},
    )
    cfg = ItemSniperConfig.from_dict(
        {"users": [{"username": "Revolt", "rares-only": False}]}
    )
    b = botmod.ItemSniperBot(ctx=ctx, config=cfg, poll_interval=0)
    b._seed_tracker = lambda: None  # type: ignore[method-assign]
    b.initialize()
    return b, client, capture_logs(b)


def test_update_queues_newly_listed_item(bot) -> None:
    b, client, _ = bot
    client.browse_items.return_value = {"data": [_raw(42)]}

    b.update()

    assert [i.item_id for i in b._items_to_buy] == [42]


def test_update_ignores_other_creators(bot) -> None:
    b, client, _ = bot
    client.browse_items.return_value = {"data": [_raw(42, creator={"id": 999})]}

    b.update()

    assert b._items_to_buy == []


def test_execute_buys_queued_items_for_each_account(bot) -> None:
    b, client, _ = bot
    client.browse_items.return_value = {"data": [_raw(42)]}
    b.update()

    b.execute()

    assert RecordingWeb.bought == [42]


def test_poll_failure_is_logged_and_cycle_continues(bot) -> None:
    b, client, logs = bot
    client.browse_items.side_effect = RuntimeError("catalog down")

    b.update()  # must not raise

    assert b._items_to_buy == []
    assert any("catalog down" in m for m in logs)
    assert b._loop_iterations == 1


def test_malformed_payload_is_logged(bot) -> None:
    b, client, logs = bot
    client.browse_items.return_value = {"data": "not a list"}

    b.update()

    assert b._items_to_buy == []
    assert any("unexpected items payload" in m for m in logs)


def test_execute_with_nothing_queued_does_nothing(bot) -> None:
    b, _, _ = bot

    b.execute()

    assert RecordingWeb.bought == []


def _cycle(b: botmod.ItemSniperBot, client: mock.Mock, item: dict[str, Any]) -> None:
    """One poll and buy pass with *item* listed, and shown the same on its own page."""
    client.browse_items.return_value = {"data": [item]}
    client.get_item.return_value = {"data": item}
    b.update()
    b.execute()


def test_free_item_is_claimed(bot) -> None:
    b, client, _ = bot

    _cycle(b, client, _raw(20, credits=0, bits=0, rare=False, stock=None))

    assert RecordingWeb.bought == [20]
    assert RecordingWeb.currencies == ["free"]


def test_free_item_that_gained_a_price_over_the_cap_is_not_bought(bot) -> None:
    b, client, logs = bot
    client.browse_items.return_value = {
        "data": [_raw(21, credits=0, bits=0, rare=False)]
    }
    client.get_item.return_value = {"data": _raw(21, credits=99_999, rare=False)}

    b.update()
    b.execute()

    assert RecordingWeb.bought == []
    assert any("Can't afford" in line for line in logs)


def test_free_item_that_gained_an_affordable_price_is_bought_at_it(bot) -> None:
    b, client, _ = bot
    client.browse_items.return_value = {
        "data": [_raw(22, credits=0, bits=0, rare=False)]
    }
    client.get_item.return_value = {"data": _raw(22, credits=450, rare=False)}

    b.update()
    b.execute()

    assert RecordingWeb.currencies == ["credits"]


def test_free_item_is_skipped_if_its_price_cannot_be_confirmed(bot) -> None:
    b, client, _ = bot
    client.browse_items.return_value = {
        "data": [_raw(23, credits=0, bits=0, rare=False)]
    }
    client.get_item.side_effect = RuntimeError("offline")

    b.update()
    b.execute()

    assert RecordingWeb.bought == []


def test_skipped_item_is_tried_again_only_when_its_price_changes(bot) -> None:
    b, client, _ = bot

    _cycle(b, client, _raw(24, credits=5000, rare=False))
    _cycle(b, client, _raw(24, credits=5000, rare=False))
    assert RecordingWeb.bought == []
    assert b._items_to_buy == []

    _cycle(b, client, _raw(24, credits=450, rare=False))
    _cycle(b, client, _raw(24, credits=400, rare=False))
    assert RecordingWeb.bought == [24]


def test_dry_run_does_not_buy_through_the_website(bot) -> None:
    b, client, logs = bot
    client.dry_run = True

    _cycle(b, client, _raw(30))

    assert RecordingWeb.bought == []
    assert any("DRY RUN" in line for line in logs)


def _paged_inventory(client: mock.Mock, pages: int) -> list[int]:
    """Serve *pages* inventory pages (item IDs 1000, 1001, ...). Returns the reads."""
    reads: list[int] = []

    def get_inventory(per_page: int, page: int) -> dict[str, Any]:
        reads.append(page)
        return {
            "data": [{"item": {"id": 999 + page}}],
            "meta": {"last_page": pages},
        }

    client.get_inventory.side_effect = get_inventory
    return reads


def test_buying_does_not_wait_for_an_inventory_read(bot) -> None:
    b, client, _ = bot  # initialize() already loaded the inventory
    reads = _paged_inventory(client, 18)

    _cycle(b, client, _raw(40))

    assert RecordingWeb.bought == [40]
    assert reads == []


def test_aging_inventory_is_refreshed_one_page_per_cycle(bot) -> None:
    b, client, _ = bot
    reads = _paged_inventory(client, 3)
    b._owned_refreshed["Revolt"] -= botmod.OWNED_CACHE_SECONDS

    for expected in ([1], [1, 2], [1, 2, 3], [1, 2, 3]):
        b.update()
        assert reads == expected
    assert b._owned["Revolt"] == {1000, 1001, 1002}


def test_item_bought_during_a_refresh_still_counts_as_owned(bot) -> None:
    b, client, _ = bot
    _paged_inventory(client, 2)
    b._owned_refreshed["Revolt"] -= botmod.OWNED_CACHE_SECONDS
    b.update()

    _cycle(b, client, _raw(41))
    b.update()

    assert b._owned["Revolt"] == {41, 1000, 1001}


def test_failed_refresh_keeps_the_old_list_and_waits(bot) -> None:
    b, client, logs = bot
    b._owned["Revolt"] = {7}
    b._owned_refreshed["Revolt"] -= botmod.OWNED_CACHE_SECONDS
    client.get_inventory.reset_mock()
    client.get_inventory.side_effect = RuntimeError("offline")

    b.update()
    b.update()

    assert client.get_inventory.call_count == 1
    assert b._owned_item_ids("Revolt") == {7}
    assert sum("Inventory refresh failed" in line for line in logs) == 1
