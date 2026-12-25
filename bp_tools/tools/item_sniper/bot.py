import sys
import time

from bp_tools.core.api import RateLimiter
from bp_tools.core.constants import RATE_LIMITS
from bp_tools.core.contracts import BotBase
from bp_tools.core.runner import RunnerContext
from bp_tools.core.web_login import WebLoginMixin
from bp_tools.core.web_session import WebSession

from .constants import (
    INVENTORY_RETRY_SECONDS,
    OWNED_CACHE_SECONDS,
    OWNED_MAX_AGE_SECONDS,
)
from .models import ItemSniperConfig, ShopItem, UserSniperConfig


class ItemSniperBot(WebLoginMixin, BotBase[ItemSniperConfig]):
    """
    Monitors newly listed items via the official API and auto-buys them.

    Detection logic:
    - Tracks ``remaining_stock`` for every item seen from creator ID 1.
    - Triggers a buy when an item is seen for the first time with stock > 0,
      or when ``remaining_stock`` goes from 0 → >0 (restock).

    Polling strategy:
    - If ``rares-only`` is off, alternates between ``rare=true`` and no filter.
    - If ``rares-only`` is on, always queries with ``rare=true``.
    """

    name = "item_sniper"
    CONFIG_CLASS = ItemSniperConfig

    def __init__(
        self,
        ctx: RunnerContext,
        config: ItemSniperConfig,
        poll_interval: float = 2.0,
        **kwargs: str,
    ) -> None:
        super().__init__(ctx, config, poll_interval=poll_interval, **kwargs)

        # item_id → last known remaining_stock (0 means was sold out)
        self._user_delays: dict[str, float] = {}
        self._stock_tracker: dict[int, int] = {}
        # item_id → last known on_sale flag
        self._on_sale_tracker: dict[int, bool] = {}
        # item_id → (credits, bits) it was skipped at for being unaffordable
        self._skipped_prices: dict[int, tuple[int, int]] = {}
        self._items_to_buy: list[ShopItem] = []
        self._loop_iterations: int = 0
        self._newest_rare: str = ""

        # Web purchases bypass ApiClient, so they get their own limiter per
        # account, using the API's trading-tier budget as a conservative cap.
        self._web_limiters: dict[str, RateLimiter] = {}
        # (username, item_id) pairs already bought or owned this session
        self._purchased: set[tuple[str, int]] = set()
        # Per-user owned item IDs from /me/inventory, cached for a while
        self._owned: dict[str, set[int]] = {}
        self._owned_refreshed: dict[str, float] = {}
        # Inventories being read page by page: username → (next page, IDs so far)
        self._inventory_reads: dict[str, tuple[int, set[int]]] = {}
        self._inventory_retry_at: float = 0.0

    def initialize(self) -> None:
        delay = 0.0 if self._ctx.dev_mode else 5.0
        for user_cfg in self.config.users:
            self._user_delays[user_cfg.username] = delay

        self._login_web_sessions([u.username for u in self.config.users])

        # Fetch initial wallets for all configured users
        for user_cfg in self.config.users:
            self._refresh_user_wallet(user_cfg.username)
        self._log_wallets()

        # Load inventories now, so the first buy doesn't have to wait for them
        for username in self._web_logins.sessions:
            if username in self._user_delays:
                self._owned_item_ids(username)

        # Seed the stock tracker so existing items aren't treated as "new"
        self._seed_tracker()

    def _seed_tracker(self) -> None:
        """Poll rares and all items once to seed trackers without buying."""
        client = self._next_get_client()
        seeded = 0

        for rare_flag, label in [(True, "rares"), (None, "all items")]:
            try:
                payload = client.browse_items(
                    sort="newest",
                    per_page=50,
                    rare=rare_flag,
                )
            except Exception as exc:
                self._error(f"Seeding {label} failed: {exc}")
                continue

            data = payload.get("data")
            if not isinstance(data, list):
                continue

            items = self._parse_items(data)
            items = [item for item in items if item.creator_id == 1]

            for item in items:
                self._stock_tracker[item.item_id] = item.remaining_stock
                self._on_sale_tracker[item.item_id] = item.on_sale
                seeded += 1

        self._info(f"Seeded tracker with {seeded} items")

    def _resolve_poll_mode(self) -> tuple[bool | None, str]:
        """Decide whether to poll rare-only or all items."""
        all_rares = all(u.rares_only for u in self.config.users)
        if all_rares:
            return True, "rares"
        if self._loop_iterations % 2 == 0:
            return True, "rares"
        return None, "items"

    def _detect_buyable(self, item: ShopItem) -> None:
        """Check a single item for buy signals (new, restocked, or newly on sale)."""
        prev_stock = self._stock_tracker.get(item.item_id)
        was_on_sale = self._on_sale_tracker.get(item.item_id)

        should_buy = False
        if item.rare:
            if prev_stock is None:
                if item.remaining_stock > 0 and item.on_sale:
                    should_buy = True
            elif prev_stock == 0 and item.remaining_stock > 0 and item.on_sale:
                self._info(f"Restock detected — {item}")
                should_buy = True
            elif was_on_sale is False and item.on_sale and item.remaining_stock > 0:
                self._info(f"Went on sale — {item}")
                should_buy = True
        else:
            if prev_stock is None and item.on_sale:
                should_buy = True
            elif was_on_sale is False and item.on_sale:
                self._info(f"Newly on sale (bits item) — {item}")
                should_buy = True

        skipped_at = self._skipped_prices.get(item.item_id)
        if (
            not should_buy
            and skipped_at is not None
            and skipped_at != (item.credits, item.bits)
            and item.on_sale
            and (item.remaining_stock > 0 or not item.rare)
        ):
            self._info(f"Price changed — {item}")
            should_buy = True

        if should_buy:
            self._skipped_prices.pop(item.item_id, None)
            self._items_to_buy.append(item)

        self._stock_tracker[item.item_id] = item.remaining_stock
        self._on_sale_tracker[item.item_id] = item.on_sale

    def _parse_items(self, data: list) -> list[ShopItem]:
        """Parse API item payloads, logging and skipping malformed entries."""
        items: list[ShopItem] = []
        for raw in data:
            try:
                items.append(ShopItem.from_api(raw))
            except Exception as exc:
                self._warn(f"Skipping malformed item — {exc}")
        return items

    def update(self) -> None:
        self._items_to_buy.clear()
        self._maintain_web_sessions()

        client = self._next_get_client()
        rare_flag, label = self._resolve_poll_mode()

        newest = f" | Newest: {self._newest_rare}" if self._newest_rare else ""
        self._log(
            f"Polling new {label}... (cycle {self._loop_iterations}){newest}",
            True,
        )

        try:
            payload = client.browse_items(
                sort="newest",
                per_page=50,
                rare=rare_flag,
            )
        except Exception as exc:
            self._error(f"Polling items failed: {exc}")
            self._loop_iterations += 1
            return

        data = payload.get("data")
        if not isinstance(data, list):
            self._error(
                "Error — unexpected items payload, missing list under key 'data'."
            )
            self._loop_iterations += 1
            return

        items = self._parse_items(data)
        items = [item for item in items if item.creator_id == 1]

        for item in items:
            if item.rare:
                self._newest_rare = f"{item.name} (ID: {item.item_id})"
                break

        for item in items:
            self._detect_buyable(item)

        self._loop_iterations += 1
        if not self._items_to_buy:
            self._warm_inventories()

    def _pick_currency(
        self,
        item: ShopItem,
        caps: UserSniperConfig,
        wallet: dict[str, int],
    ) -> tuple[str, int] | None:
        """
        Choose the best currency to buy *item* with, considering:
        1. Per-user caps (``max-credits``, ``max-bits``).
        2. Actual wallet balance.
        3. Ratio-based cheapness when both are viable.

        Free items return ``("free", 0)``.
        """
        if item.free:
            return ("free", 0)

        ratio = self.config.credit_to_bits_ratio

        credits_viable = item.credits > 0
        bits_viable = item.bits > 0

        if credits_viable and caps.max_credits is not None:
            credits_viable = item.credits <= caps.max_credits
        if bits_viable and caps.max_bits is not None:
            bits_viable = item.bits <= caps.max_bits

        if credits_viable:
            credits_viable = wallet.get("credits", 0) >= item.credits
        if bits_viable:
            bits_viable = wallet.get("bits", 0) >= item.bits

        if credits_viable and bits_viable:
            return item.best_currency(ratio)
        elif credits_viable:
            return ("credits", item.credits)
        elif bits_viable:
            return ("bits", item.bits)

        return None

    def _refresh_user_wallet(self, username: str) -> dict[str, int]:
        """Re-read a user's wallet. Keeps the last known balances on error."""
        try:
            return self._ctx.wallets.refresh(username)
        except Exception as exc:
            self._warn(f"[{username}] Wallet refresh failed — {exc}")
            return self._ctx.wallets.balances(username)

    def _get_cached_user_wallet(
        self, username: str, force: bool = False
    ) -> dict[str, int]:
        if force:
            return self._refresh_user_wallet(username)
        try:
            return self._ctx.wallets.get(username)
        except Exception as exc:
            self._warn(f"[{username}] Wallet refresh failed — {exc}")
            return self._ctx.wallets.balances(username)

    def _log_wallets(self) -> None:
        for user_cfg in self.config.users:
            username = user_cfg.username
            wallet = self._ctx.wallets.balances(username)
            caps = self.config.caps_for(username)
            credits = wallet.get("credits", 0)
            bits = wallet.get("bits", 0)
            cr_str = f"{credits:,} credits"
            if caps.max_credits is not None:
                cr_str += f" (limit: {caps.max_credits:,})"
            bt_str = f"{bits:,} bits"
            if caps.max_bits is not None:
                bt_str += f" (limit: {caps.max_bits:,})"
            self._info(f"[{username}] Wallet — {cr_str}, {bt_str}")

    def _owned_item_ids(self, username: str) -> set[int] | None:
        """
        Item IDs in the user's backpack, from ``GET /me/inventory``.

        Normally answered from memory, because :meth:`_warm_inventories` keeps
        it current. Reads everything now only if that has fallen behind.
        Returns None if the inventory could not be read.
        """
        cached = self._owned.get(username)
        age = time.time() - self._owned_refreshed.get(username, 0.0)
        if cached is not None and age < OWNED_MAX_AGE_SECONDS:
            return cached

        if self._ctx.clients.get(username) is None:
            return None
        self._inventory_reads.pop(username, None)
        try:
            while not self._read_inventory_page(username):
                pass
        except Exception as exc:
            self._inventory_reads.pop(username, None)
            self._warn(f"[{username}] Inventory check failed — {exc}")
            return None
        return self._owned[username]

    def _read_inventory_page(self, username: str) -> bool:
        """
        Read the next inventory page. True once the whole inventory was read.

        The previous list stays in use until then.
        """
        page, owned = self._inventory_reads.setdefault(username, (1, set()))
        payload = self._ctx.clients[username].get_inventory(per_page=50, page=page)
        for entry in payload.get("data", []):
            item_id = entry.get("item", {}).get("id")
            if isinstance(item_id, int):
                owned.add(item_id)
        if page < payload.get("meta", {}).get("last_page", 1):
            self._inventory_reads[username] = (page + 1, owned)
            return False

        del self._inventory_reads[username]
        # Keep items bought while the pages were being read.
        owned |= {item_id for user, item_id in self._purchased if user == username}
        self._owned[username] = owned
        self._owned_refreshed[username] = time.time()
        return True

    def _warm_inventories(self) -> None:
        """
        Refresh aging inventories one page per cycle.

        A full read takes several seconds. Doing it when an item drops would
        delay the purchase, and doing it in one go would delay noticing it.
        """
        now = time.time()
        if now < self._inventory_retry_at:
            return
        for user_cfg in self.config.users:
            username = user_cfg.username
            fresh = now - self._owned_refreshed.get(username, 0.0) < OWNED_CACHE_SECONDS
            if fresh or username not in self._web_logins.sessions:
                continue
            try:
                self._read_inventory_page(username)
            except Exception as exc:
                self._inventory_reads.pop(username, None)
                self._inventory_retry_at = now + INVENTORY_RETRY_SECONDS
                self._warn(f"[{username}] Inventory refresh failed — {exc}")
            return

    def _skip_unaffordable(self, username: str, item: ShopItem) -> None:
        """Skip *item* for now; a price change makes it worth another look."""
        self._info(f"[{username}] Can't afford / exceeds caps — skipping.")
        self._skipped_prices[item.item_id] = (item.credits, item.bits)

    def _current_item(self, username: str, item: ShopItem) -> ShopItem | None:
        """Re-read *item*; None if that fails or it is no longer on sale."""
        try:
            payload = self._next_get_client().get_item(item.item_id)
            current = ShopItem.from_api(payload["data"])
        except Exception as exc:
            self._warn(
                f"[{username}] Couldn't confirm {item.name} is still free — {exc}"
            )
            return None
        if not current.on_sale:
            self._info(f"[{username}] {item.name} is no longer on sale — skipping.")
            return None
        return current

    def _buy_for_user(self, item: ShopItem, user_cfg: UserSniperConfig) -> None:
        """Attempt to buy an item for a single user (web purchases only)."""
        if user_cfg.rares_only and not item.rare:
            return

        username = user_cfg.username
        if (username, item.item_id) in self._purchased:
            return

        owned = self._owned_item_ids(username)
        if owned is None:
            self._warn(f"[{username}] Inventory unavailable — skipping {item.name}.")
            return
        if item.item_id in owned:
            self._info(f"[{username}] Already owned — skipping {item.name}.")
            self._purchased.add((username, item.item_id))
            return

        web_session = self._web_logins.sessions.get(username)
        if web_session is None:
            self._warn(f"[{username}] No web session — skipping (web purchases only).")
            return

        wallet = self._get_cached_user_wallet(username)
        pick = self._pick_currency(item, user_cfg, wallet)
        if pick is None:
            wallet = self._refresh_user_wallet(username)
            pick = self._pick_currency(item, user_cfg, wallet)
            if pick is None:
                self._skip_unaffordable(username, item)
                return

        currency, price = pick

        delay = self._user_delays.get(username, 0.0)
        if delay > 0:
            self._info(f"[{username}] Waiting {delay:.0f}s (role restricted)...")
            time.sleep(delay)

        if currency == "free":
            # Items are sometimes listed free for a moment before their price is
            # set, and the buy form doesn't say what it will charge.
            current = self._current_item(username, item)
            if current is None:
                return
            pick = self._pick_currency(current, user_cfg, wallet)
            if pick is None:
                self._skip_unaffordable(username, current)
                return
            item = current
            currency, price = pick

        self._log(f"[{username}] Buying with {currency} ({price:,})")
        self._buy_via_web(username, item, web_session, currency)

    def _web_limiter(self, username: str) -> RateLimiter:
        """Per-account limiter for web purchases (trading-tier budget)."""
        if username not in self._web_limiters:
            tier = RATE_LIMITS["tiers"]["trading"]
            self._web_limiters[username] = RateLimiter(
                limit=int(tier["limit"]), window=int(tier["window"])
            )
        return self._web_limiters[username]

    def _buy_via_web(
        self,
        username: str,
        item: ShopItem,
        web_session: WebSession,
        currency: str,
    ) -> None:
        """Purchase an item using the web form POST."""
        if getattr(self._ctx.clients.get(username), "dry_run", False) is True:
            self._info(f"[{username}] DRY RUN — not buying {item.name}.")
            return
        try:
            self._web_limiter(username).acquire()
            result = web_session.buy_item(item_id=item.item_id, currency=currency)
        except Exception as exc:
            self._error(f"[{username}] Web buy failed — {exc}")
            return

        if result.get("already_owned"):
            self._info(f"[{username}] Already owned — skipping {item.name}.")
            self._purchased.add((username, item.item_id))
        elif result.get("success"):
            self._log(f"[{username}] Purchased! {result.get('message', 'Success')}")
            self._purchased.add((username, item.item_id))
            self._owned.setdefault(username, set()).add(item.item_id)
        else:
            self._log(f"[{username}] Buy response — {result.get('message', '?')}")
        self._refresh_user_wallet(username)

    def execute(self) -> None:
        if not self._items_to_buy:
            return

        sys.stdout.write("\a")
        sys.stdout.flush()  # terminal bell

        for item in self._items_to_buy:
            self._info(f"New/restocked item — {item} (stock: {item.remaining_stock})")
            for user_cfg in self.config.users:
                try:
                    self._buy_for_user(item, user_cfg)
                except Exception as exc:
                    self._error(f"[{user_cfg.username}] Buy step failed — {exc}")

        self._items_to_buy.clear()
