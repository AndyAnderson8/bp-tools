from dataclasses import dataclass
from typing import Any

from bp_tools.core.config_utils import parse_config
from bp_tools.core.contracts import BotConfigBase, normalize_usernames

from .constants import MAX_BUY_QUANTITY


@dataclass(frozen=True, slots=True)
class CrateOpenerConfig(BotConfigBase):
    """
    Tool config for crate_opener.

    YAML (under tools[].config)::

        username: "Revolt"
        max-credits: 20000    # most to spend on one crate, per account
        buy-quantity: 50      # crates per purchase (1 to 50)
    """

    max_credits: int = 20_000
    buy_quantity: int = MAX_BUY_QUANTITY

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CrateOpenerConfig":
        config = parse_config(cls, normalize_usernames(raw))
        if not config.usernames:
            raise ValueError("crate_opener: username required.")
        if config.max_credits <= 0:
            raise ValueError("crate_opener: max-credits must be above 0.")
        if not 1 <= config.buy_quantity <= MAX_BUY_QUANTITY:
            raise ValueError(
                f"crate_opener: buy-quantity must be 1 to {MAX_BUY_QUANTITY}."
            )
        return config


@dataclass(slots=True)
class CrateRun:
    """Progress on one crate for one account. Saved after every change."""

    username: str
    crate_id: int
    name: str
    bought: int = 0
    opened: int = 0
    spent: int = 0
    active: bool = True
    # A purchase that was sent but not yet confirmed on the crate's page
    pending_quantity: int = 0
    pending_price: int = 0
    pending_available: int = 0
    pending_credits: int = 0
