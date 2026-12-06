"""Accept trades sent between your own accounts."""

import time
from dataclasses import dataclass
from typing import Any

from bp_tools.core.contracts import BotBase
from bp_tools.core.runner import RunnerContext

from .constants import MAX_PAGES, RETRY_SECONDS
from .models import NetworkTradesConfig


@dataclass(frozen=True, slots=True)
class IncomingTrade:
    """A pending trade from one network account to another."""

    trade_id: int
    account: str  # config username of the receiving account
    sender: str  # requester's BrickPlanet username
    receiver: str  # receiver's BrickPlanet username
    received: tuple[str, ...]  # item names the receiver gets
    given: tuple[str, ...]  # item names the receiver hands over
    received_credits: int
    given_credits: int

    def describe(self) -> str:
        """One-line summary from the receiver's side."""
        gets = _side(self.received, self.received_credits)
        gives = _side(self.given, self.given_credits)
        return (
            f"trade {self.trade_id} from {self.sender}: "
            f"{self.receiver} gets {gets}; gives {gives}"
        )


def _side(items: tuple[str, ...], credits: int) -> str:
    parts = list(items)
    if credits:
        parts.append(f"{credits:,} credits")
    return ", ".join(parts) or "nothing"


def _user_id(party: Any) -> int | None:
    """User ID from a ``{"id": ..., "username": ...}`` mapping, if valid."""
    if not isinstance(party, dict):
        return None
    value = party.get("id")
    if not isinstance(value, (int, str)) or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _is_pending(trade: dict[str, Any]) -> bool:
    """
    True if the trade is still waiting for the receiver.

    The live API sends ``status: "Pending"`` with ``status_id: 0``; the docs
    show ``status: 0``. Accept either form.
    """
    status = trade.get("status_id", trade.get("status"))
    if isinstance(status, int) and not isinstance(status, bool):
        return status == 0
    return isinstance(status, str) and status.strip().lower() == "pending"


def _item_names(entries: Any) -> tuple[str, ...]:
    names: list[str] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        item = entry.get("item")
        name = item.get("name") if isinstance(item, dict) else None
        names.append(str(name) if name else f"backpack #{entry.get('backpack_id')}")
    return tuple(names)


def _credits(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def parse_incoming(
    trade: dict[str, Any],
    account: str,
    my_id: int,
    network_ids: set[int],
) -> IncomingTrade | None:
    """
    Return the trade if *account* should accept it, else None.

    Only pending trades sent TO *account* (by user ID) FROM another account
    in *network_ids* qualify. Usernames are never trusted for this check, so
    renamed accounts and lookalike names can't slip through.
    """
    trade_id = _user_id({"id": trade.get("id")})
    if trade_id is None or not _is_pending(trade):
        return None
    requester, receiver = trade.get("requester"), trade.get("receiver")
    if not isinstance(requester, dict) or not isinstance(receiver, dict):
        return None
    sender_id, receiver_id = _user_id(requester), _user_id(receiver)
    if receiver_id != my_id or sender_id is None or sender_id == my_id:
        return None
    if sender_id not in network_ids:
        return None
    return IncomingTrade(
        trade_id=trade_id,
        account=account,
        sender=str(requester.get("username") or f"user {sender_id}"),
        receiver=str(receiver.get("username") or account),
        # The requester's "giving" side is what the receiver gets.
        received=_item_names(trade.get("giving_items")),
        given=_item_names(trade.get("requesting_items")),
        received_credits=_credits(trade.get("giving_credits")),
        given_credits=_credits(trade.get("requesting_credits")),
    )


class NetworkTradesBot(BotBase[NetworkTradesConfig]):
    """
    Accepts trades sent between the configured accounts.

    Each poll reads every account's pending trades and accepts the ones
    sent by another account in the list. Trades from anyone else are
    left alone.
    """

    name = "network_trades"
    CONFIG_CLASS = NetworkTradesConfig

    def __init__(
        self,
        ctx: RunnerContext,
        config: NetworkTradesConfig,
        poll_interval: float = 30.0,
        **kwargs: str,
    ) -> None:
        missing = [name for name in config.usernames if name not in ctx.clients]
        if missing:
            raise ValueError(f"no API token for: {missing}")
        super().__init__(ctx, config, poll_interval=poll_interval, **kwargs)
        self._user_ids: dict[str, int] = {}
        self._pending: list[IncomingTrade] = []
        self._retry_at: dict[int, float] = {}

    # ------------------------------------------------------------------
    # Account lookup
    # ------------------------------------------------------------------

    def initialize(self) -> None:
        self._resolve_user_ids()

    def _resolve_user_ids(self) -> None:
        """Look up the user ID behind each account's token (retried until known)."""
        for name in self.config.usernames:
            if name in self._user_ids:
                continue
            try:
                data = self._ctx.clients[name].get_me().get("data") or {}
            except Exception as exc:
                self._warn(f"Could not look up {name}; will retry: {exc}")
                continue
            user_id = _user_id(data)
            if user_id is None:
                self._warn(f"Could not read {name}'s user ID; will retry.")
                continue
            self._user_ids[name] = user_id
            shown = data.get("username")
            label = name if not shown or shown == name else f"{name} (now {shown})"
            self._info(f"Network account {label}, ID {user_id}.")

    # ------------------------------------------------------------------
    # Bot contract
    # ------------------------------------------------------------------

    def update(self) -> None:
        """Find pending trades between network accounts."""
        self._pending = []
        if len(self._user_ids) < len(self.config.usernames):
            self._resolve_user_ids()
        network_ids = set(self._user_ids.values())
        if len(network_ids) < 2:
            self._log("Waiting to look up the network accounts...", True)
            return

        now = time.monotonic()
        self._retry_at = {tid: at for tid, at in self._retry_at.items() if at > now}
        for account in self.config.usernames:
            my_id = self._user_ids.get(account)
            if my_id is None:
                continue
            for trade in self._read_pending(account):
                incoming = parse_incoming(trade, account, my_id, network_ids)
                if incoming is not None and incoming.trade_id not in self._retry_at:
                    self._pending.append(incoming)

        self._log(f"Watching {len(network_ids)} accounts for trades between them", True)

    def execute(self) -> None:
        """Accept the trades update() found."""
        pending, self._pending = self._pending, []
        for trade in pending:
            self._accept(trade)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _read_pending(self, account: str) -> list[dict[str, Any]]:
        """Every pending trade the account sent or received."""
        client = self._ctx.clients[account]
        trades: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            try:
                payload = client.get_trades(page=page)
            except Exception as exc:
                self._warn(f"Could not read {account}'s trades: {exc}")
                break
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, list):
                self._warn(f"Unexpected trades response for {account}.")
                break
            trades.extend(t for t in data if isinstance(t, dict))
            meta = payload.get("meta") or {}
            last_page = meta.get("last_page") if isinstance(meta, dict) else None
            if not isinstance(last_page, int) or page >= last_page:
                break
        return trades

    def _accept(self, trade: IncomingTrade) -> None:
        client = self._ctx.clients[trade.account]
        # Set before the call so a failed or dry-run accept isn't repeated
        # on every poll. A successful accept leaves the pending list anyway.
        self._retry_at[trade.trade_id] = time.monotonic() + RETRY_SECONDS
        try:
            client.accept_trade(trade.trade_id)
        except Exception as exc:
            minutes = RETRY_SECONDS / 60
            self._error(
                f"Could not accept {trade.describe()} ({exc}). "
                f"Trying again in {minutes:g} minutes."
            )
            return
        verb = (
            "Would accept" if getattr(client, "dry_run", False) is True else "Accepted"
        )
        self._log(f"{verb} {trade.describe()}")
