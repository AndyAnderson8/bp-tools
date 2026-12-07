"""Proxies: parsing, rotation, no direct fallback, and real requests through them."""

import base64
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import pytest
from requests import Session
from requests.exceptions import ProxyError, ReadTimeout

from bp_tools import __main__ as cli
from bp_tools.core import api as api_mod
from bp_tools.core import proxies as px
from bp_tools.core.api import ApiClient
from bp_tools.core.config import load_config, read_proxies
from bp_tools.core.proxies import (
    NoWorkingProxies,
    ProxyPool,
    ProxyRequestError,
    parse_proxy,
    working_pool,
)
from bp_tools.tools.item_sniper import web_session as ws

USER, PASSWORD = "login", "p@ss:word"

# ---- parsing --------------------------------------------------------


@pytest.mark.parametrize(
    "entry, url",
    [
        ("1.2.3.4:8000", "http://1.2.3.4:8000"),
        ("1.2.3.4:8000:", "http://1.2.3.4:8000"),
        ("1.2.3.4:8000:me:pw", "http://me:pw@1.2.3.4:8000"),
        ("socks5://me:pw@host.example:1080", "socks5://me:pw@host.example:1080"),
    ],
)
def test_parse_formats(entry: str, url: str) -> None:
    proxy = parse_proxy(entry)
    assert proxy.url == url
    assert proxy.label == url.rsplit("@", 1)[-1].split("//")[-1]


def test_shared_login_fills_in_and_is_url_encoded() -> None:
    proxy = parse_proxy("1.2.3.4:8000:", username=USER, password=PASSWORD)
    assert proxy.url == "http://login:p%40ss%3Aword@1.2.3.4:8000"


def test_entry_login_wins_over_shared_login() -> None:
    proxy = parse_proxy("1.2.3.4:8000:me:pw", username=USER, password=PASSWORD)
    assert proxy.url == "http://me:pw@1.2.3.4:8000"


@pytest.mark.parametrize(
    "entry", ["", "1.2.3.4", "1.2.3.4:x", "1.2.3.4:0", "1.2.3.4:1:2", "ftp://h:1"]
)
def test_parse_rejects_bad_entries(entry: str) -> None:
    with pytest.raises(ValueError):
        parse_proxy(entry)


def test_repr_never_shows_credentials() -> None:
    proxy = parse_proxy("1.2.3.4:8000", username=USER, password=PASSWORD)
    assert PASSWORD not in repr(proxy) and "p%40ss" not in repr(proxy)


# ---- config ---------------------------------------------------------


def _config(tmp_path: Path, proxies: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(
        'api_tokens:\n  - username: "A"\n    token: "t"\ntools: []\n' + proxies,
        encoding="utf-8",
    )
    return path


def test_config_mapping_form(tmp_path: Path) -> None:
    path = _config(
        tmp_path,
        "proxies:\n  username: login\n  password: secret\n"
        "  servers:\n    - 1.2.3.4:10150:\n    - 1.2.3.4:10149:\n",
    )
    cfg = load_config(path)
    assert [p.label for p in cfg.proxies] == ["1.2.3.4:10150", "1.2.3.4:10149"]
    assert cfg.proxies[0].url == "http://login:secret@1.2.3.4:10150"


def test_config_list_form_and_no_proxies(tmp_path: Path) -> None:
    assert len(load_config(_config(tmp_path, "proxies:\n  - 1.2.3.4:1\n")).proxies) == 1
    assert load_config(_config(tmp_path, "")).proxies == ()


def test_disabled_proxies_are_not_used_but_can_be_checked(tmp_path: Path) -> None:
    path = _config(tmp_path, "proxies:\n  enabled: false\n  servers: [1.2.3.4:1]\n")
    assert load_config(path).proxies == ()
    proxies, enabled = read_proxies(path)
    assert (len(proxies), enabled) == (1, False)


@pytest.mark.parametrize(
    "block, error",
    [
        ("proxies:\n  servers: []\n", "lists no servers"),
        ("proxies:\n  type: ftp\n  servers: [h:1]\n", "type"),
        ("proxies:\n  server: [h:1]\n", "unknown keys"),
        ("proxies:\n  servers: [h:1, h:1]\n", "twice"),
        ("proxies:\n  enabled: yes please\n  servers: [h:1]\n", "enabled"),
    ],
)
def test_config_errors(tmp_path: Path, block: str, error: str) -> None:
    with pytest.raises((TypeError, ValueError), match=error):
        load_config(_config(tmp_path, block))


# ---- pool -----------------------------------------------------------


def _pool(*ports: int) -> ProxyPool:
    return ProxyPool(
        parse_proxy(f"127.0.0.1:{p}", username=USER, password=PASSWORD) for p in ports
    )


def test_pool_cycles_per_request() -> None:
    pool = _pool(1, 2, 3)
    assert [pool.next().label[-1] for _ in range(4)] == ["1", "2", "3", "1"]


def test_pool_skips_proxies_marked_down() -> None:
    pool = _pool(1, 2)
    pool.mark_down(pool._proxies[0])
    assert [pool.next().label[-1] for _ in range(3)] == ["2", "2", "2"]


def test_pool_never_falls_back_to_direct_when_all_are_down() -> None:
    pool = _pool(1, 2)
    pool.mark_down(pool._proxies[1], seconds=10)
    pool.mark_down(pool._proxies[0], seconds=60)
    # Still a proxy, never a direct connection: the one that is back soonest.
    assert pool.next().label == "127.0.0.1:2"


def test_empty_pool_is_rejected() -> None:
    with pytest.raises(ValueError):
        ProxyPool([])


def test_failed_request_is_not_resent_and_hides_credentials() -> None:
    pool = _pool(1, 2)
    session = mock.Mock()
    url = pool._proxies[0].url
    session.request.side_effect = ReadTimeout(f"timed out via {url} ({PASSWORD})")

    with pytest.raises(ProxyRequestError) as info:
        pool.request(session, "POST", "https://example.test/buy")

    assert session.request.call_count == 1  # may have reached the site: no resend
    assert PASSWORD not in str(info.value) and "p%40ss" not in str(info.value)
    assert "127.0.0.1:1" in str(info.value)


def test_unreachable_proxy_moves_to_the_next_one() -> None:
    pool = _pool(1, 2)
    session = mock.Mock()
    session.request.side_effect = [ProxyError("refused"), "response"]

    assert pool.request(session, "GET", "https://example.test/") == "response"
    used = [c.kwargs["proxies"]["https"] for c in session.request.call_args_list]
    assert [u.rsplit(":", 1)[-1] for u in used] == ["1", "2"]


def test_all_proxies_unreachable_raises_without_going_direct() -> None:
    pool = _pool(1, 2)
    session = mock.Mock()
    session.request.side_effect = ProxyError("refused")

    with pytest.raises(ProxyRequestError, match="any proxy"):
        pool.request(session, "GET", "https://example.test/")
    assert all("proxies" in c.kwargs for c in session.request.call_args_list)


def test_working_pool_drops_dead_and_refuses_when_none_work(monkeypatch) -> None:
    pool = _pool(1, 2)
    monkeypatch.setattr(
        ProxyPool,
        "check",
        lambda self: [(self._proxies[0], "refused"), (self._proxies[1], None)],
    )
    logged: list[tuple[str, str]] = []
    assert working_pool(pool, lambda m, lvl: logged.append((m, lvl))).labels == [
        "127.0.0.1:2"
    ]
    assert logged and logged[0][1] == "WARN"

    monkeypatch.setattr(
        ProxyPool, "check", lambda self: [(p, "refused") for p in self._proxies]
    )
    with pytest.raises(NoWorkingProxies):
        working_pool(pool, lambda *_: None)


# ---- real requests through local proxies ----------------------------


class _ProxyHandler(BaseHTTPRequestHandler):
    """Plain HTTP forward proxy stand-in that requires a login."""

    seen: list[tuple[int, str, str | None]] = []
    expected_auth = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()

    def _answer(self) -> None:
        auth = self.headers.get("Proxy-Authorization")
        _ProxyHandler.seen.append((self.server.server_port, self.path, auth))
        if auth != self.expected_auth:
            self.send_response(407)
            self.end_headers()
            return
        body = json.dumps({"data": {"via": self.server.server_port}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer

    def log_message(self, *_args) -> None:
        pass


@pytest.fixture()
def local_proxies():
    _ProxyHandler.seen = []
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler) for _ in range(2)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    yield [s.server_port for s in servers]
    for server in servers:
        server.shutdown()
        server.server_close()


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_api_client_rotates_through_real_proxies_with_login(
    local_proxies, monkeypatch
) -> None:
    monkeypatch.setattr(api_mod, "BASE_URL", "http://bp.test/api/v1")
    # An inherited NO_PROXY must not send anything straight from your IP.
    monkeypatch.setenv("NO_PROXY", "*")
    client = ApiClient(token="t", proxy_pool=_pool(*local_proxies))

    vias = [client.get("/me")["data"]["via"] for _ in range(3)]

    assert vias == [local_proxies[0], local_proxies[1], local_proxies[0]]
    assert all(path == "http://bp.test/api/v1/me" for _, path, _ in _ProxyHandler.seen)
    assert all(auth == _ProxyHandler.expected_auth for *_, auth in _ProxyHandler.seen)


def test_dead_proxy_is_skipped_for_real(local_proxies, monkeypatch) -> None:
    monkeypatch.setattr(api_mod, "BASE_URL", "http://bp.test/api/v1")
    client = ApiClient(token="t", proxy_pool=_pool(_closed_port(), local_proxies[0]))

    assert client.get("/me")["data"]["via"] == local_proxies[0]
    assert client.get("/me")["data"]["via"] == local_proxies[0]  # dead one still down


def test_web_session_goes_through_the_pool(local_proxies) -> None:
    session = ws.WebSession.__new__(ws.WebSession)
    session.username = "Revolt"
    session._session = Session()
    session._proxy_pool = _pool(local_proxies[1])
    session._retry_at = 0.0

    response = session._send("GET", "http://bp.test/login")

    assert response.json()["data"]["via"] == local_proxies[1]


def test_check_proxies_command(local_proxies, tmp_path: Path) -> None:
    dead = _closed_port()
    path = _config(
        tmp_path,
        f"proxies:\n  enabled: false\n  username: {USER}\n  password: '{PASSWORD}'\n"
        f"  servers: ['127.0.0.1:{local_proxies[0]}', '127.0.0.1:{dead}']\n",
    )
    with mock.patch.object(px, "CHECK_URL", "http://bp.test/robots.txt"):
        assert cli.main(["--config", str(path), "--check-proxies"]) == 1
    # Only the working proxy was reached, with the shared login.
    assert [port for port, *_ in _ProxyHandler.seen] == [local_proxies[0]]
    assert _ProxyHandler.seen[0][2] == _ProxyHandler.expected_auth


def test_socks_proxy_that_refuses_moves_to_the_next_one() -> None:
    """Needs PySocks; a refused SOCKS connection was never sent to the site."""
    ports = [_closed_port(), _closed_port()]
    pool = ProxyPool(parse_proxy(f"socks5h://127.0.0.1:{p}") for p in ports)

    with pytest.raises(ProxyRequestError, match="any proxy") as info:
        pool.request(Session(), "GET", "http://bp.test/")

    assert all(str(p) in str(info.value) for p in ports)  # both were tried
