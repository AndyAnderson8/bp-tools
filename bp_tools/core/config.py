from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from bp_tools.core.config_utils import parse_config
from bp_tools.core.proxies import PROXY_SCHEMES, Proxy, parse_proxy


@dataclass(frozen=True, slots=True)
class UserToken:
    """
    One account from ``api_tokens``.

    ``password`` and ``2fa-pin`` are only needed for web purchases.
    """

    username: str
    token: str
    password: str | None = None
    two_factor_code: str | None = None


@dataclass(frozen=True, slots=True)
class ToolConfig:
    """
    One entry from ``tools``.

    ``poll_interval`` is None when ``poll-interval`` is omitted, in which
    case the bot's own default is used.
    """

    uuid: str
    enabled: bool = True
    poll_interval: float | None = None
    config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AppConfig:
    users: list[UserToken]
    tools: dict[str, ToolConfig]  # keyed by UUID
    dev_mode: bool = False
    # Optional allowlist for round-robin read requests. Omitted means all
    # configured accounts, preserving the historical behavior.
    read_usernames: list[str] | None = None
    # Outbound proxies, used in turn for every request. Empty = direct.
    proxies: tuple[Proxy, ...] = ()


def _records(data: dict[str, Any], key: str, cls: type) -> list[Any]:
    """Parse a top-level list of mappings into dataclass instances."""
    raw = data.get(key, [])
    if not isinstance(raw, list):
        raise TypeError(f"{key} must be a list")
    records = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise TypeError(f"{key}[{index}] must be a mapping")
        if "two-factor-code" in entry:
            raise TypeError(f"{key}[{index}]: rename 'two-factor-code' to '2fa-pin'")
        if "2fa-pin" in entry:
            # YAML key "2fa-pin" maps to the two_factor_code field.
            entry = dict(entry)
            entry["two-factor-code"] = entry.pop("2fa-pin")
        records.append(parse_config(cls, entry, _path=f"{key}[{index}]."))
    return records


_PROXY_KEYS = {"enabled", "type", "username", "password", "servers"}


def _str_or_none(raw: dict[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise TypeError(f"proxies.{key} must be a string")
    return str(value)


def _proxy_settings(raw: dict[str, Any]) -> tuple[bool, str, list[Any]]:
    unknown = sorted(set(raw) - _PROXY_KEYS)
    if unknown:
        raise TypeError(f"proxies has unknown keys: {unknown}")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise TypeError("proxies.enabled must be true or false")
    scheme = str(raw.get("type", "http")).lower()
    if scheme not in PROXY_SCHEMES:
        raise ValueError(f"proxies.type must be one of {', '.join(PROXY_SCHEMES)}")
    servers = raw.get("servers") or []
    if not isinstance(servers, list):
        raise TypeError("proxies.servers must be a list")
    return enabled, scheme, servers


def _server_entry(entry: Any, index: int) -> str:
    # Unquoted "1.2.3.4:8000:" (as providers often list them) is read by
    # YAML as a one-key mapping {"1.2.3.4:8000": None}.
    if isinstance(entry, dict) and len(entry) == 1:
        key, value = next(iter(entry.items()))
        if value is None and isinstance(key, str):
            entry = key
    if not isinstance(entry, str):
        raise TypeError(f"proxies.servers[{index}] must be a string")
    return entry


def _parse_proxies(raw: Any, *, include_disabled: bool = False) -> tuple[Proxy, ...]:
    """
    Parse ``proxies``: a list of entries, or a mapping with shared settings::

        proxies:
          enabled: true          # optional, default true
          type: http             # http (default), https, socks5 or socks5h
          username: "login"      # used by entries without their own
          password: "secret"
          servers:
            - "1.2.3.4:8000"
    """
    if raw is None:
        return ()
    if isinstance(raw, list):
        raw = {"servers": raw}
    if not isinstance(raw, dict):
        raise TypeError("proxies must be a list or a mapping")
    enabled, scheme, servers = _proxy_settings(raw)
    username = _str_or_none(raw, "username")
    password = _str_or_none(raw, "password")
    proxies: list[Proxy] = []
    for index, entry in enumerate(servers):
        try:
            proxy = parse_proxy(
                _server_entry(entry, index),
                username=username,
                password=password,
                scheme=scheme,
            )
        except ValueError as exc:
            raise ValueError(f"proxies.servers[{index}]: {exc}") from None
        if any(p.label == proxy.label for p in proxies):
            raise ValueError(f"proxies.servers has {proxy.label} twice")
        proxies.append(proxy)
    if enabled and not proxies:
        raise ValueError("proxies is enabled but lists no servers")
    return tuple(proxies) if enabled or include_disabled else ()


def read_proxies(path: Path) -> tuple[tuple[Proxy, ...], bool]:
    """
    Every proxy listed in ``config.yaml``, even if switched off.

    :returns: ``(proxies, enabled)``.
    """
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    raw = data.get("proxies") if isinstance(data, dict) else None
    enabled = not (isinstance(raw, dict) and raw.get("enabled") is False)
    return _parse_proxies(raw, include_disabled=True), enabled


def load_config(path: Path) -> AppConfig:
    """
    Load and validate ``config.yaml``.

    :raises TypeError: On malformed structure or field types.
    """
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise TypeError("config.yaml must be a mapping")

    users: list[UserToken] = _records(data, "api_tokens", UserToken)
    tools_list: list[ToolConfig] = _records(data, "tools", ToolConfig)

    tools: dict[str, ToolConfig] = {}
    for tool in tools_list:
        if tool.uuid in tools:
            raise ValueError(f"tools: duplicate uuid {tool.uuid}")
        tools[tool.uuid] = tool

    dev_mode = data.get("dev-mode", False)
    if not isinstance(dev_mode, bool):
        raise TypeError("dev-mode must be true or false")
    read_usernames = data.get("read-usernames")
    if read_usernames is not None:
        if not isinstance(read_usernames, list) or not all(
            isinstance(name, str) and name for name in read_usernames
        ):
            raise TypeError("read-usernames must be a list of usernames")
        if not read_usernames:
            raise ValueError("read-usernames must not be empty when specified")
        unknown = sorted(set(read_usernames) - {user.username for user in users})
        if unknown:
            raise ValueError(f"read-usernames has no API token for: {unknown}")
    return AppConfig(
        users=users,
        tools=tools,
        dev_mode=dev_mode,
        read_usernames=read_usernames,
        proxies=_parse_proxies(data.get("proxies")),
    )
