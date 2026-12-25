"""crate_opener against a small fake of the shop's crate page and endpoints."""

import json
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from log_capture import capture_logs

from bp_tools.core import web_login
from bp_tools.core.config import AppConfig, UserToken
from bp_tools.core.runner import RunnerContext
from bp_tools.core.web_session import WebRateLimited
from bp_tools.tools.crate_opener.bot import CrateOpenerBot
from bp_tools.tools.crate_opener.models import CrateOpenerConfig
from bp_tools.tools.crate_opener.page import parse_crate_page

OLD, NEW = 100, 200
REWARDS = {1: "Common Hat", 2: "Rare Sword", 3: "God's Hammer"}


class FakeSite:
    """One account, one crate. ``prizes`` is what opening gives, in order."""

    def __init__(self, prizes: list[int], price: int = 50, credits: int = 100_000):
        self.prizes, self.price, self.credits = prizes, price, credits
        self.owned: dict[int, int] = {}
        self.available = 0
        self.buys: list[int] = []
        self.opens: list[int] = []
        self.on_sale = True
        self.signed_in = True
        self.reject = False  # refuse purchases without saying so
        self.lose_crates = False  # take the credits but deliver nothing
        self.buy_error: Exception | None = None  # raised after the sale goes through
        self.listed = [self.crate(OLD)]

    def crate(self, crate_id: int) -> dict[str, Any]:
        return {
            "id": crate_id,
            "name": f"Crate {crate_id}",
            "type_id": 2,
            "creator": {"id": 1},
            "on_sale": self.on_sale,
            "credits": self.price,
            "stock": None,
        }

    def page(self) -> str:
        cards = "".join(
            f'<div><a href="https://x/shop/{i}/s"><img src="a.png"></a>'
            f'<div><a href="https://x/shop/{i}/s">\n {name.replace(chr(39), "&#039;")}'
            f" </a></div><div>Accessory</div>"
            + (f"<div>You own {self.owned[i]}</div>" if self.owned.get(i) else "")
            + "<button>Trade Up</button> 1/25</div>"
            for i, name in REWARDS.items()
        )
        options = "".join(
            f'<option value="{n}">{n}</option>'
            for n in range(1, min(self.available, 10) + 1)
        )
        section = (
            f'<select id="crate-quantity">{options}</select>'
            f'<div id="crate-count-label">{self.available} crates available</div>'
        )
        return (
            ('<a href="https://x/logout">Out</a>' if self.signed_in else "")
            + '<a href="https://x/shop/999/unrelated">Other</a>'
            + (section if self.available else "")
            + '<div id="crate-contents-modal"><p>3 possible rewards across 3 tiers</p>'
            + f"<div>{cards}</div></div>"
            + '<a href="https://x/shop/998/unrelated">You own 5</a>'
            + "<script>document.getElementById('crate-count-label')</script>"
        )


class FakeWeb:
    """WebSession stand-in backed by a :class:`FakeSite`."""

    site: FakeSite
    logins = 0

    def __init__(self, *_a: Any, **_k: Any) -> None:
        FakeWeb.logins += 1
        self.paused = False
        self.expired = 0

    def ensure_fresh_session(self) -> None:
        pass

    def expire(self) -> None:
        self.expired += 1

    def item_page(self, _item_id: int) -> str:
        return self.site.page()

    def buy_item(self, _id: int, currency: str, quantity: int) -> dict[str, Any]:
        assert currency == "credits"
        self.site.buys.append(quantity)
        if self.site.reject:
            return {"success": False, "message": "Verification failed."}
        self.site.credits -= quantity * self.site.price
        if not self.site.lose_crates:
            self.site.available += quantity
        if self.site.buy_error is not None:
            error, self.site.buy_error = self.site.buy_error, None
            raise error
        return {"success": True, "message": "ok"}

    def open_crates(self, _crate_id: int, quantity: int) -> list[str]:
        assert quantity <= min(10, self.site.available)
        self.site.opens.append(quantity)
        self.site.available -= quantity
        won = [self.site.prizes.pop(0) if self.site.prizes else 1 for _ in range(quantity)]
        for item_id in won:
            self.site.owned[item_id] = self.site.owned.get(item_id, 0) + 1
        return [REWARDS[i] for i in won]


@pytest.fixture()
def make(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(web_login, "WebSession", FakeWeb)

    def factory(site: FakeSite, **config: Any) -> tuple[CrateOpenerBot, list[str]]:
        FakeWeb.site, FakeWeb.logins = site, 0
        client = mock.Mock(dry_run=False)
        client.browse_items.side_effect = lambda **_k: {"data": list(site.listed)}
        client.get_item.side_effect = lambda i: {"data": site.crate(i)}
        client.get_me.side_effect = lambda: {
            "data": {"username": "Revolt", "wallets": {"credits": site.credits}}
        }
        ctx = RunnerContext(
            config=AppConfig(users=[UserToken("Revolt", "t", "pw")], tools={}),
            clients={"Revolt": client},
            config_dir=tmp_path,
        )
        cfg = CrateOpenerConfig.from_dict({"username": "Revolt", **config})
        bot = CrateOpenerBot(ctx=ctx, config=cfg, poll_interval=0)
        logs = capture_logs(bot)
        bot.initialize()
        return bot, logs

    return factory


def _release(bot: CrateOpenerBot, site: FakeSite) -> None:
    """See the shop once, then put the new crate in it."""
    bot.run_once()
    site.listed.insert(0, site.crate(NEW))


def _run(bot: CrateOpenerBot, cycles: int = 400) -> None:
    for _ in range(cycles):
        bot.run_once()


def test_crates_already_out_are_ignored(make) -> None:
    site = FakeSite([])
    bot, _ = make(site)
    _run(bot, 5)
    assert site.buys == []


def test_buys_50_opens_10_at_a_time_and_stops_when_complete(make) -> None:
    site = FakeSite([1] * 60 + [2, 3])
    bot, logs = make(site)
    _release(bot, site)
    _run(bot)

    assert site.buys == [50, 50]
    assert site.opens == [10] * 10  # everything bought gets opened
    assert site.credits == 100_000 - 100 * 50
    assert any("you own all 3 items" in line for line in logs)


def test_nothing_is_bought_if_every_reward_is_owned(make) -> None:
    site = FakeSite([])
    site.owned = {1: 1, 2: 1, 3: 1}
    bot, _ = make(site)
    _release(bot, site)
    _run(bot, 10)
    assert site.buys == []


def test_never_spends_more_than_the_limit(make) -> None:
    site = FakeSite([1] * 1000, price=75)
    bot, logs = make(site, **{"max-credits": 20_000})
    _release(bot, site)
    _run(bot)

    assert sum(site.buys) == 266  # 266 × 75 = 19,950
    assert max(site.buys) == 50
    assert sum(site.opens) == 266
    assert any("20,000 credit limit" in line and "Rare Sword" in line for line in logs)


def test_restart_keeps_the_amount_spent(make) -> None:
    site = FakeSite([1] * 1000)
    bot, _ = make(site, **{"max-credits": 5_000})
    _release(bot, site)
    _run(bot, 3)
    assert site.buys == [50]

    bot, logs = make(site, **{"max-credits": 5_000})
    _run(bot)
    assert any("Resuming" in line for line in logs)
    assert sum(site.buys) == 100


def test_purchase_that_timed_out_after_going_through_is_counted(make) -> None:
    site = FakeSite([1] * 1000)
    site.buy_error = TimeoutError("read timed out")
    bot, _ = make(site, **{"max-credits": 5_000})
    _release(bot, site)
    _run(bot)
    assert sum(site.buys) == 100


def test_rate_limit_after_the_purchase_is_counted_too(make) -> None:
    site = FakeSite([1] * 1000)
    site.buy_error = WebRateLimited("429", retry_after=1)
    bot, _ = make(site, **{"max-credits": 5_000})
    _release(bot, site)
    _run(bot)
    assert sum(site.buys) == 100


def test_gives_up_when_the_site_keeps_refusing(make) -> None:
    site = FakeSite([])
    site.reject = True
    bot, logs = make(site)
    _release(bot, site)
    _run(bot)

    assert len(site.buys) == 3
    assert any("Verification failed." in line for line in logs)
    assert any("3 failures in a row" in line for line in logs)


def test_stops_at_once_if_credits_leave_without_crates_arriving(make) -> None:
    site = FakeSite([])
    site.lose_crates = True
    bot, logs = make(site)
    _release(bot, site)
    _run(bot)

    assert site.buys == [50]
    assert any("didn't show up" in line for line in logs)


def test_does_not_buy_from_a_signed_out_page(make) -> None:
    site = FakeSite([])
    site.signed_in = False
    bot, _ = make(site)
    _release(bot, site)
    _run(bot, 10)
    assert site.buys == []


def test_stops_when_the_crate_goes_off_sale(make) -> None:
    site = FakeSite([1] * 1000)
    bot, logs = make(site)
    _release(bot, site)
    _run(bot, 3)
    site.on_sale = False
    _run(bot)

    assert site.buys == [50]
    assert sum(site.opens) == 50
    assert any("off sale" in line for line in logs)


def test_crates_you_already_had_are_left_unopened(make) -> None:
    site = FakeSite([1, 2, 3])
    site.available = 4
    bot, _ = make(site, **{"buy-quantity": 5})
    _release(bot, site)
    _run(bot)
    assert site.available == 4


def test_damaged_progress_file_turns_the_bot_off(make, tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "crate_opener.json").write_text("{", encoding="utf-8")
    site = FakeSite([])
    bot, logs = make(site)
    assert bot.enabled is False
    assert any("damaged" in line for line in logs)


def test_dry_run_buys_nothing_and_saves_nothing(make, tmp_path: Path) -> None:
    site = FakeSite([])
    bot, logs = make(site)
    bot._ctx.clients["Revolt"].dry_run = True
    bot = CrateOpenerBot(ctx=bot._ctx, config=bot.config, poll_interval=0)
    logs = capture_logs(bot)
    bot.initialize()
    _release(bot, site)
    _run(bot, 5)

    assert site.buys == []
    assert any("DRY RUN" in line for line in logs)
    assert not (tmp_path / "data" / "crate_opener.json").exists()


def test_progress_file_is_readable_json(make, tmp_path: Path) -> None:
    site = FakeSite([1, 2, 3])
    bot, _ = make(site)
    _release(bot, site)
    _run(bot)
    data = json.loads((tmp_path / "data" / "crate_opener.json").read_text())
    assert data["seen"] == [OLD, NEW]
    assert data["runs"][0]["spent"] == 2_500
    assert data["runs"][0]["active"] is False


@pytest.mark.parametrize(
    "config",
    [{}, {"username": "R", "buy-quantity": 51}, {"username": "R", "max-credits": 0}],
)
def test_bad_config_is_rejected(config: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        CrateOpenerConfig.from_dict(config)


def test_page_reads_rewards_and_ownership_only_from_the_contents_list() -> None:
    site = FakeSite([])
    site.owned, site.available = {1: 1_2, 3: 1}, 37
    page = parse_crate_page(site.page())

    assert page.signed_in is True
    assert {i: (r.name, r.owned) for i, r in page.rewards.items()} == {
        1: ("Common Hat", 12),
        2: ("Rare Sword", 0),
        3: ("God's Hammer", 1),
    }
    assert (page.available, page.max_open, page.expected_rewards) == (37, 10, 3)
