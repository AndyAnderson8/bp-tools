from dataclasses import dataclass
from typing import Any

from bp_tools.core.config_utils import parse_config
from bp_tools.core.contracts import BotConfigBase, normalize_usernames


@dataclass(frozen=True, slots=True)
class NetworkTradesConfig(BotConfigBase):
    """
    Tool config for network_trades.

    Every listed account accepts trades sent to it by any other listed
    account. YAML (under tools[].config)::

        usernames: ["Revolt", "RevoIt"]
    """

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "NetworkTradesConfig":
        config: NetworkTradesConfig = parse_config(cls, normalize_usernames(raw))
        names = config.usernames
        if len(set(names)) != len(names):
            raise ValueError("usernames has duplicates")
        if len(names) < 2:
            raise ValueError("usernames needs at least two accounts to trade between")
        return config
