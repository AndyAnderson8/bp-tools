import sys
import time
from pathlib import Path

from bp_tools.core.api import RateLimiter
from bp_tools.core.constants import RATE_LIMITS
from bp_tools.core.contracts import BotBase
from bp_tools.core.runner import RunnerContext


from .constants import (
    LOGIN_RETRY_BASE_SECONDS,
    LOGIN_RETRY_MAX_SECONDS,
    OWNED_CACHE_SECONDS,
)
from .models import ItemSniperConfig, ShopItem, UserSniperConfig
from .web_session import PinRequired, WebRateLimited, WebSession


class ItemSniperBot(BotBase[ItemSniperConfig]):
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

        # Per-user web sessions (form purchases), created in initialize()
        self._web_sessions: dict[str, WebSession] = {}
        # Accounts waiting for an emailed PIN: username → PIN file path
        self._pending_pins: dict[str, Path | None] = {}
        # Accounts whose web login failed: username → (retry at, failures)
        self._login_retries: dict[str, tuple[float, int]] = {}
        # Web purchases bypass ApiClient, so they get their own limiter per
        # account, using the API's trading-tier budget as a conservative cap.
        self._web_limiters: dict[str, RateLimiter] = {}
        # (username, item_id) pairs already bought or owned this session
        self._purchased: set[tuple[str, int]] = set()
        # Per-user owned item IDs from /me/inventory, cached for a while
        self._owned: dict[str, set[int]] = {}
        self._owned_refreshed: dict[str, float] = {}

    def initialize(self) -> None:
        delay = 0.0 if self._ctx.dev_mode else 5.0
        for user_cfg in self.config.users:
            self._user_delays[user_cfg.username] = delay

        self._login_web_sessions()

        # Fetch initial wallets for all configured users
        for user_cfg in self.config.users:
            self._refresh_user_wallet(user_cfg.username)
        self._log_wallets()

        # Seed the stock tracker so existing items aren't treated as "new"
        self._seed_tracker()

    def _device_cookie_file(self, username: str) -> Path | None:
        """Where the trusted-device cookie for *username* is kept (None = not kept)."""
        config_dir = self._ctx.config_dir
        if config_dir is None:
            return None
        return config_dir / "data" / "web_sessions" / f"{username}.json"

    def _pin_file(self, username: str) -> Path | None:
        """Where the emailed PIN for *username* is written (None = not kept)."""
        config_dir = self._ctx.config_dir
        if config_dir is None:
            return None
        return config_dir / "data" / "2fa" / f"{username}.pin"

    def _password_for(self, username: str) -> str | None:
        for token in self._ctx.config.users:
            if token.username == username:
                return token.password
        return None

    def _wait_for_pin(self, username: str, exc: Exception) -> None:
        """Park *username* until a PIN file is filled in. Other bots keep running."""
        self._web_sessions.pop(username, None)
        pin_file = self._pin_file(username)
        self._pending_pins[username] = pin_file
        self._warn(f"[{username}] {exc}. Purchases paused until the PIN is written.")

    def _login_web_sessions(self) -> None:
        """Log in a web session for each configured user and report the result."""
        tokens = {u.username: u for u in self._ctx.config.users}
        for user_cfg in self.config.users:
            username = user_cfg.username
            token = tokens.get(username)
            if token is None or not token.password:
                self._info(f"[{username}] LOGIN SKIPPED — no password in config")
                continue
            self._login(username)

    def _site_username(self, username: str) -> str:
        """
        The account's current name on BrickPlanet, from ``GET /me``.

        Config usernames are labels for API tokens. After an account is
        renamed on the site, the label no longer works in the login form.
        """
        data = self._ctx.clients[username].get_me().get("data") or {}
        name = data.get("username") if isinstance(data, dict) else None
        if not isinstance(name, str) or not name:
            raise RuntimeError(f"[{username}] /me did not return a username.")
        return name

    def _new_web_session(
        self, username: str, two_factor_code: str | None
    ) -> tuple[WebSession, str]:
        """Log in *username* under its current site name; return the session and name."""
        login_name = self._site_username(username)
        session = WebSession(
            username=username,
            password=self._password_for(username) or "",
            two_factor_code=two_factor_code,
            cookie_file=self._device_cookie_file(username),
            pin_file=self._pin_file(username),
            login_name=login_name,
            proxy_pool=self._ctx.proxy_pool,
        )
        return session, login_name

    @staticmethod
    def _signed_in_as(username: str, login_name: str) -> str:
        return "" if login_name == username else f" as {login_name}"

    def _login(self, username: str) -> None:
        """Log in one account; on failure, schedule another try."""
        token = next(u for u in self._ctx.config.users if u.username == username)
        try:
            session, login_name = self._new_web_session(username, token.two_factor_code)
        except PinRequired as exc:
            self._login_retries.pop(username, None)
            self._wait_for_pin(username, exc)
            return
        except ConnectionRefusedError as exc:
            # The site rejected the credentials. Retrying the same password
            # can't help and repeated bad logins can lock the account.
            self._login_retries.pop(username, None)
            self._error(
                f"[{username}] LOGIN FAILED — {exc} Purchases stay off for this "
                "account until the password in config.yaml is fixed and bp-tools "
                "restarts."
            )
            return
        except Exception as exc:
            delay = self._schedule_login_retry(username, exc)
            self._warn(
                f"[{username}] LOGIN FAILED — {exc} Trying again in {delay:.0f}s."
            )
            return
        self._web_sessions[username] = session
        self._login_retries.pop(username, None)
        self._info(f"[{username}] LOGIN OK{self._signed_in_as(username, login_name)}")

    def _schedule_login_retry(self, username: str, exc: Exception) -> float:
        """Record a failed login and return how long to wait before the next try."""
        _, failures = self._login_retries.get(username, (0.0, 0))
        failures += 1
        delay = min(
            LOGIN_RETRY_BASE_SECONDS * 2 ** (failures - 1), LOGIN_RETRY_MAX_SECONDS
        )
        if isinstance(exc, WebRateLimited):
            delay = max(delay, exc.retry_after)
        self._login_retries[username] = (time.monotonic() + delay, failures)
        return delay

    def _retry_logins(self) -> None:
        """Try again for accounts whose login failed, once their wait is over."""
        now = time.monotonic()
        for username, (retry_at, _) in list(self._login_retries.items()):
            if now >= retry_at:
                self._login(username)

    def _check_pins(self) -> None:
        """Use any PIN written into a waiting account's PIN file, then delete the file."""
        for username, pin_file in list(self._pending_pins.items()):
            if pin_file is None or not pin_file.exists():
                continue
            pin = pin_file.read_text(encoding="utf-8").strip()
            if not pin:
                continue
            pin_file.unlink()
            del self._pending_pins[username]
            try:
                session, login_name = self._new_web_session(username, pin)
                self._web_sessions[username] = session
                signed_in_as = self._signed_in_as(username, login_name)
                self._info(f"[{username}] LOGIN OK{signed_in_as} (PIN accepted)")
            except PinRequired as exc:
                self._wait_for_pin(username, exc)
            except Exception as exc:
                # Recreate the empty PIN file so a corrected PIN can be written.
                self._warn(f"[{username}] PIN login failed — {exc}")
                pin_file.touch(exist_ok=True)
                self._pending_pins[username] = pin_file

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

    def _check_web_sessions(self) -> None:
        """Re-login any web session older than 24 hours."""
        for username, web_session in list(self._web_sessions.items()):
            try:
                web_session.ensure_fresh_session()
            except PinRequired as exc:
                self._wait_for_pin(username, exc)
            except Exception as exc:
                self._warn(f"[{username}] 24h session refresh failed — {exc}")

    def update(self) -> None:
        self._items_to_buy.clear()
        self._check_pins()
        self._retry_logins()
        self._check_web_sessions()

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

        Cached for ``OWNED_CACHE_SECONDS``; a successful buy adds to the cache.
        Returns None if the inventory could not be read.
        """
        now = time.time()
        cached = self._owned.get(username)
        if cached is not None and now - self._owned_refreshed[username] < (
            OWNED_CACHE_SECONDS
        ):
            return cached

        client = self._ctx.clients.get(username)
        if client is None:
            return None

        owned: set[int] = set()
        page = 1
        try:
            while True:
                payload = client.get_inventory(per_page=50, page=page)
                for entry in payload.get("data", []):
                    item_id = entry.get("item", {}).get("id")
                    if isinstance(item_id, int):
                        owned.add(item_id)
                last_page = payload.get("meta", {}).get("last_page", 1)
                if page >= last_page:
                    break
                page += 1
        except Exception as exc:
            self._warn(f"[{username}] Inventory check failed — {exc}")
            return None

        self._owned[username] = owned
        self._owned_refreshed[username] = now
        return owned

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

        web_session = self._web_sessions.get(username)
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
