"""
Optional outbound proxies.

When proxies are configured, every HTTP request (API and website) goes
through the next proxy in turn, and nothing is ever sent directly from your
own IP. A proxy that can't be reached is skipped for a minute; the request
moves on to the next proxy instead.
"""

import threading
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from requests import Response, Session
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ConnectTimeout, ProxyError, RequestException
from urllib3.exceptions import NewConnectionError

# Seconds to wait for a connection, then for a response.
HTTP_TIMEOUT = (10.0, 60.0)

PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")
# How long a proxy that failed to connect is skipped.
PROXY_DOWN_SECONDS = 60.0
# Most proxies one request tries before giving up.
MAX_PROXY_ATTEMPTS = 3
# Any HTTP answer from here proves the proxy reaches BrickPlanet.
CHECK_URL = "https://www.brickplanet.com/robots.txt"


class ProxyRequestError(RuntimeError):
    """A request through a proxy failed. The message never holds credentials."""


class NoWorkingProxies(RuntimeError):
    """Proxies are configured but none of them work, so nothing may be sent."""


@dataclass(frozen=True, slots=True)
class Proxy:
    """One proxy server. ``url`` holds credentials, so only ``label`` is shown."""

    label: str  # host:port
    url: str = field(repr=False)  # scheme://user:pass@host:port
    password: str = field(default="", repr=False)

    def as_requests(self) -> dict[str, str]:
        return {"http": self.url, "https": self.url}


def _split_url(text: str) -> tuple[str, str, int | None, str | None, str | None]:
    parts = urlsplit(text)
    try:
        port = parts.port
    except ValueError:
        port = None
    user = unquote(parts.username) if parts.username else None
    pwd = unquote(parts.password) if parts.password else None
    return parts.scheme.lower(), parts.hostname or "", port, user, pwd


def _split_plain(text: str) -> tuple[str, int | None, str | None, str | None]:
    pieces = text.split(":")
    while len(pieces) > 2 and pieces[-1] == "":
        pieces.pop()  # "host:port:" → "host:port"
    if len(pieces) not in (2, 4):
        raise ValueError(
            f"proxy '{_safe(text)}' should be host:port or host:port:user:pass"
        )
    port = int(pieces[1]) if pieces[1].isdigit() else None
    if len(pieces) == 2:
        return pieces[0], port, None, None
    return pieces[0], port, pieces[2] or None, pieces[3] or None


def parse_proxy(
    entry: str,
    *,
    username: str | None = None,
    password: str | None = None,
    scheme: str = "http",
) -> Proxy:
    """
    Parse one proxy entry.

    Accepts ``host:port``, ``host:port:user:pass`` (a trailing ``:`` is
    fine) or a URL like ``socks5://user:pass@host:port``. *username* and
    *password* fill in credentials the entry doesn't have.

    :raises ValueError: On a malformed entry or unsupported scheme.
    """
    text = str(entry).strip()
    if not text:
        raise ValueError("proxy entry is empty")
    if "://" in text:
        scheme, host, port, user, pwd = _split_url(text)
    else:
        host, port, user, pwd = _split_plain(text)
    if scheme not in PROXY_SCHEMES:
        raise ValueError(f"proxy type must be one of {', '.join(PROXY_SCHEMES)}")
    if not host or port is None or not 0 < port < 65536:
        raise ValueError(
            f"proxy '{_safe(text)}' needs a host and a port from 1 to 65535"
        )
    return _build(scheme, host, port, user or username, pwd or password)


def _build(
    scheme: str, host: str, port: int, user: str | None, pwd: str | None
) -> Proxy:
    auth = ""
    if user:
        auth = quote(user, safe="")
        if pwd:
            auth += ":" + quote(pwd, safe="")
        auth += "@"
    label = f"{host}:{port}"
    return Proxy(label=label, url=f"{scheme}://{auth}{label}", password=pwd or "")


def _safe(text: str) -> str:
    """An entry for error messages: host and port only."""
    if "://" in text:
        parts = urlsplit(text)
        return f"{parts.hostname}:{parts.port}" if parts.hostname else "?"
    return ":".join(text.split(":")[:2])


class ProxyPool:
    """
    Hands out proxies in turn, one per request, shared by every client.

    Never falls back to a direct connection: when every proxy is marked
    down, the one that has been down longest is used anyway.
    """

    def __init__(self, proxies: Iterable[Proxy]) -> None:
        self._proxies = list(proxies)
        if not self._proxies:
            raise ValueError("a proxy pool needs at least one proxy")
        self._lock = threading.Lock()
        self._index = 0
        self._down_until: dict[str, float] = {}

    def __len__(self) -> int:
        return len(self._proxies)

    @property
    def labels(self) -> list[str]:
        return [p.label for p in self._proxies]

    def next(self) -> Proxy:
        """The next proxy in turn, skipping ones that recently failed."""
        with self._lock:
            now = time.monotonic()
            count = len(self._proxies)
            for offset in range(count):
                proxy = self._proxies[(self._index + offset) % count]
                if self._down_until.get(proxy.label, 0.0) <= now:
                    self._index = (self._index + offset + 1) % count
                    return proxy
            proxy = min(self._proxies, key=lambda p: self._down_until[p.label])
            self._index = (self._proxies.index(proxy) + 1) % count
            return proxy

    def mark_down(self, proxy: Proxy, seconds: float = PROXY_DOWN_SECONDS) -> None:
        with self._lock:
            self._down_until[proxy.label] = time.monotonic() + seconds

    def redact(self, text: str) -> str:
        """Remove every proxy URL and password from *text*."""
        for proxy in self._proxies:
            text = text.replace(proxy.url, proxy.label)
            if proxy.password:
                text = text.replace(proxy.password, "***")
                text = text.replace(quote(proxy.password, safe=""), "***")
        return text

    def request(
        self, session: Session, method: str, url: str, **kwargs: Any
    ) -> Response:
        """
        Send one request through the next proxy.

        If the proxy can't be reached, the request never got to the site, so
        it is safe to send it through the next proxy (up to
        :data:`MAX_PROXY_ATTEMPTS`). Any other failure is raised as
        :class:`ProxyRequestError` without retrying, so a purchase is never
        sent twice.
        """
        kwargs.setdefault("timeout", HTTP_TIMEOUT)
        failures: list[str] = []
        for _ in range(min(len(self), MAX_PROXY_ATTEMPTS)):
            proxy = self.next()
            try:
                return session.request(
                    method, url, proxies=proxy.as_requests(), **kwargs
                )
            except RequestException as exc:
                if not _never_sent(exc):
                    raise ProxyRequestError(
                        f"Request via proxy {proxy.label} failed: "
                        f"{self._reason(exc)}"
                    ) from None
                self.mark_down(proxy)
                failures.append(f"{proxy.label}: {self._reason(exc)}")
        raise ProxyRequestError(
            "Could not reach any proxy (" + "; ".join(failures) + ")"
        ) from None

    def _reason(self, exc: Exception) -> str:
        return self.redact(f"{type(exc).__name__}: {exc}")

    def check(self, url: str | None = None) -> list[tuple[Proxy, str | None]]:
        """
        Try every proxy once, in parallel.

        :returns: ``(proxy, error)`` pairs; *error* is None when it works.
        """

        target = url or CHECK_URL

        def probe(proxy: Proxy) -> tuple[Proxy, str | None]:
            with Session() as session:
                session.trust_env = False
                try:
                    session.get(
                        target, proxies=proxy.as_requests(), timeout=HTTP_TIMEOUT[0]
                    )
                    return proxy, None
                except RequestException as exc:
                    return proxy, self._reason(exc)

        with ThreadPoolExecutor(max_workers=min(16, len(self))) as pool:
            return list(pool.map(probe, self._proxies))

    def without(self, dead: Iterable[Proxy]) -> "ProxyPool":
        """A new pool without *dead* proxies."""
        dead_labels = {p.label for p in dead}
        return ProxyPool(p for p in self._proxies if p.label not in dead_labels)


def working_pool(pool: ProxyPool, log: Any) -> ProxyPool:
    """
    Check every proxy and return a pool of the ones that work.

    :param log: ``log(message, level)`` callable for the results.
    :raises NoWorkingProxies: If none work.
    """
    results = pool.check()
    dead = [proxy for proxy, error in results if error is not None]
    for proxy, error in results:
        if error is not None:
            log(f"Proxy {proxy.label} doesn't work, skipping it: {error}", "WARN")
    if len(dead) == len(pool):
        raise NoWorkingProxies(
            f"None of the {len(pool)} proxies work, so nothing was sent. Fix them or "
            "set proxies.enabled to false (that sends requests from your own IP)."
        )
    return pool.without(dead) if dead else pool


def _never_sent(exc: RequestException) -> bool:
    """
    True if the request failed before it could reach the site.

    HTTP proxies report that as ProxyError or ConnectTimeout; a SOCKS proxy
    that refuses the connection shows up as a ConnectionError caused by
    NewConnectionError.
    """
    if isinstance(exc, (ProxyError, ConnectTimeout)):
        return True
    if isinstance(exc, RequestsConnectionError) and exc.args:
        reason = getattr(exc.args[0], "reason", None)
        return isinstance(reason, NewConnectionError)
    return False


def configure_session(session: Session, pool: "ProxyPool | None") -> None:
    """
    Stop *session* from reading proxy settings from the environment.

    With a pool, an inherited ``NO_PROXY`` could otherwise send requests
    straight from your own IP.
    """
    if pool is not None:
        session.trust_env = False


def send(
    session: Session, pool: "ProxyPool | None", method: str, url: str, **kwargs: Any
) -> Response:
    """Send through the pool if there is one, else directly (with a timeout)."""
    if pool is not None:
        return pool.request(session, method, url, **kwargs)
    kwargs.setdefault("timeout", HTTP_TIMEOUT)
    return session.request(method, url, **kwargs)
