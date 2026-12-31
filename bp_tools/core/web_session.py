"""Browser-style session for BrickPlanet web purchases.

Reimplements the pre-v1.0.0 ``aqua_sniper`` technique: log in via the
web form to obtain session cookies + CSRF token, then buy items through
the standard ``POST /shop/{id}/buy-item`` form endpoint instead of the
API ``POST /items/{id}/buy``.
"""

import json
import re
import time
from pathlib import Path
from typing import Any, NoReturn

from requests import HTTPError, Response, Session

from bp_tools.core.proxies import ProxyPool, configure_session, send
from bp_tools.core.utils import log_event

# BrickPlanet web base (not the API base)
_WEB_BASE = "https://www.brickplanet.com"
_COOKIE_DOMAIN = "www.brickplanet.com"
# Set by the site when a 2FA verify is submitted with trust_device=1.
_DEVICE_COOKIE = "bp_2fa_device"

# Maximum session lifetime before forced re-login (24 hours in seconds)
SESSION_LIFETIME_SECONDS = 86400

# Regex to extract the CSRF _token from an HTML page's hidden input
_TOKEN_RE = re.compile(
    r'<input[^>]+name=["\']_token["\'][^>]+value=["\']([^"\']+)["\']',
    re.IGNORECASE,
)


def _json_error(exc: HTTPError) -> str:
    """The site's own message from a failed JSON request, or the HTTP error."""
    try:
        data = exc.response.json()
    except (AttributeError, ValueError):
        return str(exc)
    return str(data.get("error") or data.get("message") or exc)


class WebSessionError(RuntimeError):
    """Session could not be used (login failed, or still in backoff)."""


class WebRateLimited(WebSessionError):
    """The site answered 429; requests are paused until ``retry_at``."""

    def __init__(self, message: str, retry_after: float = 0.0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PinRequired(WebSessionError):
    """The site emailed a PIN and none was available; see ``pin_file``."""


class WebSession:
    """
    Authenticated browser session for BrickPlanet.

    Logs in with username/password, maintains session cookies
    (``brickplanet_session``, ``XSRF-TOKEN``), and exposes a
    :meth:`buy_item` method that submits the purchase form.
    Automatically kills and re-establishes session every 24 hours.
    Failed logins and 429 responses back off exponentially instead of
    retrying on every cycle.
    """

    # Failed re-login backoff: 30s, 60s, 120s ... capped at 10 minutes
    _BACKOFF_BASE_SECONDS = 30.0
    _BACKOFF_MAX_SECONDS = 600.0
    # Used when a 429 has no usable Retry-After header
    _DEFAULT_RETRY_AFTER_SECONDS = 300.0

    def __init__(
        self,
        username: str,
        password: str,
        two_factor_code: str | None = None,
        cookie_file: Path | None = None,
        pin_file: Path | None = None,
        login_name: str | None = None,
        proxy_pool: ProxyPool | None = None,
    ) -> None:
        """
        :param username: Config label, used in logs.
        :param login_name: Name typed into the login form. Defaults to
            *username*; differs when the account was renamed on the site.
        """
        self.username = username
        self._login_name = login_name or username
        self._proxy_pool = proxy_pool
        self._password = password
        self._two_factor_code = two_factor_code
        self._cookie_file = cookie_file
        self._pin_file = pin_file
        self._loaded_device_cookie: str | None = None
        self._session: Session = Session()
        configure_session(self._session, proxy_pool)
        self._token: str = ""
        self._created_at: float = 0.0
        self._retry_at: float = 0.0
        self._failures: int = 0

        self._login()

    # ------------------------------------------------------------------
    # Trusted-device cookie (bp_2fa_device): skips email 2FA for ~30 days
    # ------------------------------------------------------------------

    def _load_device_cookie(self) -> None:
        self._loaded_device_cookie = None
        if self._cookie_file is None or not self._cookie_file.exists():
            return
        try:
            value = json.loads(self._cookie_file.read_text(encoding="utf-8"))[
                _DEVICE_COOKIE
            ]
        except (ValueError, KeyError, TypeError):
            return
        if isinstance(value, str) and value:
            self._session.cookies.set(_DEVICE_COOKIE, value, domain=_COOKIE_DOMAIN)
            self._loaded_device_cookie = value

    def _drop_device_cookie(self) -> None:
        """Forget the loaded cookie; a 2FA prompt means the site no longer trusts it."""
        cookies = self._session.cookies
        for cookie in [c for c in cookies if c.name == _DEVICE_COOKIE]:
            cookies.clear(cookie.domain, cookie.path, cookie.name)

    def _save_device_cookie(self) -> None:
        if self._cookie_file is None:
            return
        # The site may set its cookie on another domain than the loaded one, which
        # leaves both in the jar. cookies.get() raises on duplicates.
        values = [c.value for c in self._session.cookies if c.name == _DEVICE_COOKIE]
        renewed = [v for v in values if v and v != self._loaded_device_cookie]
        if not renewed:
            return
        value = renewed[-1]
        self._cookie_file.parent.mkdir(parents=True, exist_ok=True)
        self._cookie_file.write_text(
            json.dumps({_DEVICE_COOKIE: value}), encoding="utf-8"
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _extract_token(self, response: Response) -> None:
        """Extract the CSRF ``_token`` from an HTML response body."""
        match = _TOKEN_RE.search(response.text)
        if match:
            self._token = match.group(1)

    def _send(self, method: str, url: str, **kwargs: Any) -> Response:
        """
        Send a request on the session, honouring 429 responses.

        On 429 the session is paused until ``Retry-After`` has elapsed and
        :class:`WebRateLimited` is raised.
        """
        response = send(self._session, self._proxy_pool, method, url, **kwargs)
        if response.status_code == 429:
            try:
                retry_after = float(response.headers.get("Retry-After", ""))
            except ValueError:
                retry_after = self._DEFAULT_RETRY_AFTER_SECONDS
            self._retry_at = max(self._retry_at, time.time() + retry_after)
            raise WebRateLimited(
                f"[{self.username}] Rate limited by site (429), "
                f"pausing {retry_after:.0f}s.",
                retry_after=retry_after,
            )
        response.raise_for_status()
        return response

    def _login(self) -> None:
        """
        Authenticate via the web login form.

        1. GET /login — seeds cookies and grabs the initial CSRF token.
        2. POST /login — submits credentials with the CSRF token.
        """
        self._session.close()
        self._session = Session()
        configure_session(self._session, self._proxy_pool)
        self._token = ""
        self._load_device_cookie()

        # Step 1: GET the login page to seed cookies + grab _token
        login_page = self._send("GET", f"{_WEB_BASE}/login")
        self._extract_token(login_page)

        if not self._token:
            raise ConnectionError(
                f"[{self.username}] Could not extract CSRF token from login page."
            )

        # Step 2: POST credentials
        response = self._send(
            "POST",
            f"{_WEB_BASE}/login",
            data={
                "_token": self._token,
                "username": self._login_name,
                "password": self._password,
            },
            allow_redirects=True,
        )

        # Accounts with email 2FA are redirected to a code-entry page
        used_2fa = "/email-2fa" in response.url
        if used_2fa:
            response = self._submit_email_2fa(response)

        # Refresh the token from the redirected page
        self._extract_token(response)

        # Verify login succeeded - the page title should be "Home | BrickPlanet"
        if "Home | BrickPlanet" not in response.text:
            if used_2fa and self._pin_file is not None:
                # PINs are single-use, so retrying this one can never work.
                self._two_factor_code = None
                self._request_pin("2FA PIN was rejected (wrong, expired or used).")
            if used_2fa:
                raise WebSessionError(
                    f"[{self.username}] 2FA PIN was rejected. It may be wrong, "
                    "expired, or already used. Get a new PIN from email and "
                    "update '2fa-pin'."
                )
            raise ConnectionRefusedError(
                f"[{self.username}] Web login failed — check username/password."
            )

        self._created_at = time.time()
        self._save_device_cookie()
        self._failures = 0
        self._retry_at = 0.0

    def _request_pin(self, reason: str) -> NoReturn:
        """Create an empty PIN file so the user knows where to put the code."""
        assert self._pin_file is not None
        self._pin_file.parent.mkdir(parents=True, exist_ok=True)
        self._pin_file.touch(exist_ok=True)
        raise PinRequired(
            f"[{self.username}] {reason} Write the newest emailed PIN into "
            f"{self._pin_file}"
        )

    def _submit_email_2fa(self, page: Response) -> Response:
        """
        Submit the emailed 6-digit code on the 2FA page.

        Codes are single-use and expire, so a stored code only works for
        the login it was issued for. Without one, login fails with a clear
        message instead of a generic "check password" error.
        """
        if not self._two_factor_code and self._pin_file is not None:
            self._request_pin("Account requires email 2FA.")
        if not self._two_factor_code:
            raise WebSessionError(
                f"[{self.username}] Account requires email 2FA. Add a "
                "'2fa-pin' to its api_tokens entry, or disable 2FA "
                "on the account."
            )
        self._drop_device_cookie()
        self._extract_token(page)
        action = re.search(r'<form[^>]*action="([^"]*email-2fa[^"]*)"', page.text)
        url = action.group(1) if action else f"{_WEB_BASE}/account/email-2fa/verify"
        return self._send(
            "POST",
            url,
            data={
                "_token": self._token,
                "code": self._two_factor_code,
                "trust_device": "1",
            },
            allow_redirects=True,
        )

    def _is_stale(self) -> bool:
        return time.time() - self._created_at >= SESSION_LIFETIME_SECONDS

    @property
    def paused(self) -> bool:
        """True while waiting out a rate limit or a failed login."""
        return time.time() < self._retry_at

    def expire(self) -> None:
        """Log in again before the next request."""
        self._created_at = 0.0

    def ensure_fresh_session(self) -> None:
        """
        Re-login if the session is older than 24 hours.

        While in backoff this returns without trying; :meth:`buy_item`
        refuses to submit on a stale session.
        """
        if not self._is_stale() or time.time() < self._retry_at:
            return

        log_event(
            f"[WebSession] [{self.username}] Session reached 24h limit — "
            "re-logging in...",
            level="INFO",
        )
        try:
            self._login()
        except Exception:
            self._failures += 1
            delay = min(
                self._BACKOFF_BASE_SECONDS * 2 ** (self._failures - 1),
                self._BACKOFF_MAX_SECONDS,
            )
            self._retry_at = max(self._retry_at, time.time() + delay)
            raise

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def _require_ready(self) -> None:
        """Raise unless requests can be sent now, renewing a day-old login."""
        if time.time() < self._retry_at:
            raise WebSessionError(
                f"[{self.username}] Web session paused until backoff ends."
            )
        if self._is_stale():
            self.ensure_fresh_session()
            if self._is_stale():
                raise WebSessionError(
                    f"[{self.username}] Session expired and re-login is pending."
                )

    def item_page(self, item_id: int) -> str:
        """HTML of an item's shop page, as this account sees it."""
        self._require_ready()
        response = self._send("GET", f"{_WEB_BASE}/shop/{item_id}")
        self._extract_token(response)
        return response.text

    def open_crates(self, crate_id: int, quantity: int) -> list[str]:
        """
        Open *quantity* owned crates and return the names of the prizes.

        :raises WebSessionError: If the site refuses.
        """
        self._require_ready()
        try:
            response = self._send(
                "POST",
                f"{_WEB_BASE}/shop/{crate_id}/open-crate",
                json={"quantity": quantity},
                headers={
                    "X-CSRF-TOKEN": self._token,
                    "Accept": "application/json",
                    "X-Requested-With": "XMLHttpRequest",
                },
            )
        except HTTPError as exc:
            raise WebSessionError(f"[{self.username}] {_json_error(exc)}") from exc
        data = response.json()
        if not data.get("success"):
            raise WebSessionError(
                f"[{self.username}] {data.get('error') or 'Crates were not opened.'}"
            )
        return [str(prize.get("name", "?")) for prize in data.get("wonPrizes") or []]

    @staticmethod
    def _form_currency(page: str) -> str | None:
        """The currency value in the item page's own buy form, if it has one."""
        form = re.search(
            r'<form[^>]*action="[^"]*/buy-item"[^>]*>(.*?)</form>',
            page,
            re.DOTALL | re.IGNORECASE,
        )
        if form is None:
            return None
        for tag in re.findall(r"<(?:input|button)[^>]*>", form.group(1), re.IGNORECASE):
            if re.search(r'name=["\']currency["\']', tag):
                value = re.search(r'value=["\'](\d+)["\']', tag)
                if value:
                    return value.group(1)
        return None

    def buy_item(
        self,
        item_id: int,
        currency: str = "credits",
        quantity: int = 1,
    ) -> dict:
        """
        Purchase an item via the web form endpoint.

        ``POST /shop/{item_id}/buy-item`` with the CSRF token and
        currency parameter, mimicking a browser form submission.

        :param item_id: The shop item ID to purchase.
        :param currency: ``"credits"``, ``"bits"`` or ``"free"``.
        :param quantity: Copies to buy in this one purchase.
        :returns: Dict with ``success`` bool and ``message`` str.
        :raises WebSessionError: If the session is stale and cannot be renewed yet.
        :raises WebRateLimited: If the site returned 429.
        """
        self._require_ready()

        # Refresh the CSRF token by visiting the item page first
        item_page = self._send("GET", f"{_WEB_BASE}/shop/{item_id}")
        self._extract_token(item_page)

        # Map currency name to the numeric type the form expects
        currency_type: int | str = 2 if currency == "bits" else 1
        if currency == "free":
            currency_type = self._form_currency(item_page.text) or currency_type

        response = self._send(
            "POST",
            f"{_WEB_BASE}/shop/{item_id}/buy-item",
            data={
                "_token": self._token,
                "currency": currency_type,
                "quantity": quantity,
            },
            allow_redirects=True,
        )

        # Refresh CSRF token for next request
        self._extract_token(response)

        # Check for success indicators in the response
        text = response.text
        # The page says "You own this" after buying, too. It only means the item
        # was owned before if it already said so before the purchase.
        if "You own this" in text and "You own this" not in item_page.text:
            return {"success": True, "message": "Purchase successful (web)"}
        if "You own this" in text:
            return {
                "success": False,
                "already_owned": True,
                "message": "Already owned",
            }
        if "successfully" in text.lower():
            return {
                "success": True,
                "message": "Purchase successful (web)",
            }

        # Try to extract an error message
        error_match = re.search(
            r'<div[^>]*class="[^"]*alert[^"]*"[^>]*>(.*?)</div>',
            text,
            re.DOTALL,
        )
        error_msg = error_match.group(1).strip() if error_match else "Unknown error"

        return {
            "success": False,
            "message": f"Purchase may have failed: {error_msg}",
        }
