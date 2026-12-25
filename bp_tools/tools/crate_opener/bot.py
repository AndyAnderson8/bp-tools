from collections import Counter
from typing import Any

from bp_tools.core.contracts import BotBase
from bp_tools.core.runner import RunnerContext
from bp_tools.core.web_login import WebLoginMixin
from bp_tools.core.web_session import WebRateLimited, WebSession

from .constants import CRATE_TYPE_ID, MAX_FAILURES, OFFICIAL_CREATOR_ID
from .models import CrateOpenerConfig, CrateRun
from .page import CratePage, parse_crate_page
from .state import CrateState

RATE_LIMITED = "Rate limited."


class CrateOpenerBot(WebLoginMixin, BotBase[CrateOpenerConfig]):
    """
    Buys and opens each new official crate until the account owns every reward.

    One purchase or one opening happens per cycle, so other bots keep running.
    Before each purchase the crate's page is read again to see what is still
    missing, and the purchase is saved first and confirmed from the page after,
    so a crash or timeout can't lose track of money already spent.
    """

    name: str = "crate_opener"
    CONFIG_CLASS = CrateOpenerConfig

    def __init__(
        self,
        ctx: RunnerContext,
        config: CrateOpenerConfig,
        poll_interval: float = 6.0,
        **kwargs: str,
    ) -> None:
        super().__init__(ctx, config, poll_interval=poll_interval, **kwargs)
        path = ctx.config_dir / "data" / "crate_opener.json" if ctx.config_dir else None
        self._state = CrateState(None if self._dry_run else path)
        # Failed steps since the last crate that was bought or opened
        self._failures: Counter[tuple[str, int]] = Counter()
        # What the site said about each account's last purchase
        self._buy_result: dict[str, str] = {}

    @property
    def _dry_run(self) -> bool:
        clients = (self._ctx.clients.get(u) for u in self.config.usernames)
        return any(getattr(c, "dry_run", False) is True for c in clients)

    def initialize(self) -> None:
        try:
            self._state.load()
        except ValueError as exc:
            self._error(f"{exc}. Fix or delete it, then restart. Not running.")
            self.enabled = False
            return
        self._login_web_sessions(self.config.usernames)
        for run in self._active_runs():
            self._info(
                f"[{run.username}] Resuming {run.name} — {run.bought} bought, "
                f"{run.opened} opened, {run.spent:,} credits spent"
            )

    def _active_runs(self) -> list[CrateRun]:
        users = set(self.config.usernames)
        return [r for r in self._state.runs if r.active and r.username in users]

    # ------------------------------------------------------------------
    # Finding new crates
    # ------------------------------------------------------------------

    def update(self) -> None:
        self._maintain_web_sessions()
        if self._active_runs():
            return

        self._log("Watching for new crates...", True)
        payload = self._next_get_client().browse_items(
            sort="newest", item_type=CRATE_TYPE_ID, per_page=50
        )
        crates = [
            c
            for c in payload.get("data") or []
            if c.get("type_id") == CRATE_TYPE_ID
            and (c.get("creator") or {}).get("id") == OFFICIAL_CREATOR_ID
        ]

        if self._state.seen is None:
            # First run: crates that are already out don't count as new.
            if not crates:
                self._warn("The shop listed no crates; trying again.")
                return
            self._state.seen = {int(c["id"]) for c in crates}
            self._state.save()
            self._info(f"Watching for new crates ({len(crates)} already out)")
            return

        for crate in crates:
            crate_id = int(crate["id"])
            if crate_id in self._state.seen or not crate.get("on_sale"):
                continue
            name = str(crate.get("name") or crate_id)
            self._highlight(f"New crate — {name} (ID: {crate_id})")
            self._state.seen.add(crate_id)
            if self._dry_run:
                self._info(f"DRY RUN — not buying {name}")
                continue
            self._state.runs += [
                CrateRun(username, crate_id, name) for username in self.config.usernames
            ]
            self._state.save()

    # ------------------------------------------------------------------
    # Buying and opening
    # ------------------------------------------------------------------

    def execute(self) -> None:
        for run in self._active_runs():
            session = self._web_logins.sessions.get(run.username)
            if session is None or session.paused:
                self._log(f"[{run.username}] Waiting for the website login...", True)
                continue
            try:
                self._step(run, session)
            except WebRateLimited as exc:
                self._warn(str(exc))
            except Exception as exc:
                key = (run.username, run.crate_id)
                self._failures[key] += 1
                self._warn(f"[{run.username}] {run.name}: {exc}")
                if self._failures[key] >= MAX_FAILURES:
                    self._finish(run, f"{MAX_FAILURES} failures in a row")

    def _step(self, run: CrateRun, session: WebSession) -> None:
        """Do the next single thing for *run*: confirm, open, buy or finish."""
        page = parse_crate_page(session.item_page(run.crate_id))
        if not page.signed_in:
            session.expire()
            raise RuntimeError("the site showed the page signed out; logging in again")
        if not page.rewards or len(page.rewards) > page.expected_rewards:
            # Without a reliable list there is no telling when to stop buying.
            raise RuntimeError("couldn't read the crate's reward list")

        self._settle_purchase(run, page)
        if not run.active:
            return

        unopened = run.bought - run.opened
        if unopened > 0 and page.available > 0:
            self._open(run, session, min(unopened, page.available, page.max_open))
            return
        run.opened = run.bought  # anything left was opened or moved elsewhere

        if not page.missing:
            self._finish(run, f"you own all {len(page.rewards)} items")
            return
        self._buy(run, session, page)

    def _settle_purchase(self, run: CrateRun, page: CratePage) -> None:
        """Count the last purchase, using how many crates actually arrived."""
        if not run.pending_quantity:
            return
        quantity, price = run.pending_quantity, run.pending_price
        arrived = min(quantity, max(0, page.available - run.pending_available))
        charged = arrived * price
        if arrived < quantity:
            credits = self._ctx.wallets.refresh(run.username).get("credits", 0)
            # Never count less than what left the wallet.
            charged = max(charged, min(quantity * price, run.pending_credits - credits))

        run.bought += arrived
        run.spent += charged
        run.pending_quantity = 0
        self._state.save()
        if arrived:
            self._log(
                f"[{run.username}] Bought {arrived} × {run.name} for {charged:,} "
                f"credits ({run.spent:,} of {self.config.max_credits:,} spent)"
            )
        if arrived == quantity:
            self._failures[(run.username, run.crate_id)] = 0
            return
        if charged > arrived * price:
            self._finish(run, "credits were spent but the crates didn't show up")
            return
        result = self._buy_result.get(run.username, "")
        if result != RATE_LIMITED:
            raise RuntimeError(f"tried to buy {quantity}, got {arrived}. {result}")

    def _open(self, run: CrateRun, session: WebSession, quantity: int) -> None:
        prizes = session.open_crates(run.crate_id, quantity)
        run.opened += quantity
        self._failures[(run.username, run.crate_id)] = 0
        self._state.save()
        won = ", ".join(f"{n} × {name}" for name, n in Counter(prizes).most_common())
        self._log(f"[{run.username}] Opened {quantity} × {run.name} — {won}")

    def _buy(self, run: CrateRun, session: WebSession, page: CratePage) -> None:
        item: dict[str, Any] = self._next_get_client().get_item(run.crate_id)["data"]
        price = int(item.get("credits") or 0)
        missing = ", ".join(r.name or str(r.item_id) for r in page.missing)
        if not item.get("on_sale"):
            self._finish(run, f"it went off sale. Still missing: {missing}")
            return
        if price <= 0:
            self._finish(run, "it isn't sold for credits")
            return

        credits = self._ctx.wallets.refresh(run.username).get("credits", 0)
        left = self.config.max_credits - run.spent
        quantity = min(self.config.buy_quantity, left // price, credits // price)
        if item.get("stock"):
            quantity = min(quantity, int(item.get("remaining_stock") or 0))
        if quantity <= 0:
            if left < price:
                reason = f"it reached the {self.config.max_credits:,} credit limit"
            elif credits < price:
                reason = "the account is out of credits"
            else:
                reason = "it sold out"
            self._finish(run, f"{reason}. Still missing: {missing}")
            return

        run.pending_quantity = quantity
        run.pending_price = price
        run.pending_available = page.available
        run.pending_credits = credits
        self._state.save()
        self._log(f"[{run.username}] Buying {quantity} × {run.name} — need {missing}")
        # Whatever happens here, the next cycle checks the page for what arrived.
        self._buy_result[run.username] = ""
        try:
            result = session.buy_item(run.crate_id, "credits", quantity)
        except WebRateLimited:
            self._buy_result[run.username] = RATE_LIMITED
            raise
        self._buy_result[run.username] = str(result.get("message", ""))

    def _finish(self, run: CrateRun, reason: str) -> None:
        run.active = False
        self._state.save()
        self._highlight(
            f"[{run.username}] Done with {run.name} — {reason} "
            f"({run.opened} opened, {run.spent:,} credits spent)"
        )
