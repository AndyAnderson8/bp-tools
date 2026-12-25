"""Website logins shared by every bot that buys through the site."""

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bp_tools.core.constants import LOGIN_RETRY_BASE_SECONDS, LOGIN_RETRY_MAX_SECONDS
from bp_tools.core.web_session import PinRequired, WebRateLimited, WebSession


@dataclass(slots=True)
class WebLogins:
    """Login state for a run. Held by the runner context, so bots share it."""

    sessions: dict[str, WebSession] = field(default_factory=dict)
    # Accounts waiting for an emailed PIN: username → PIN file path
    pending_pins: dict[str, Path | None] = field(default_factory=dict)
    # Accounts whose web login failed: username → (retry at, failures)
    retries: dict[str, tuple[float, int]] = field(default_factory=dict)
    # Accounts that already had their first login attempt
    attempted: set[str] = field(default_factory=set)


class WebLoginMixin:
    """
    Website login for bots, with PIN prompts and retries.

    Bots using the same account share one session, so an account logs in (and
    asks for a PIN) once however many bots use it. Call
    :meth:`_login_web_sessions` from ``initialize()`` and
    :meth:`_maintain_web_sessions` at the start of every ``update()``.
    """

    _ctx: Any

    @property
    def _web_logins(self) -> WebLogins:
        return self._ctx.web_logins

    def _login_web_sessions(self, usernames: list[str]) -> None:
        """Log in each account that no other bot has logged in yet."""
        for username in usernames:
            if username in self._web_logins.attempted:
                continue
            self._web_logins.attempted.add(username)
            if not self._password_for(username):
                self._info(f"[{username}] LOGIN SKIPPED — no password in config")
                continue
            self._login(username)

    def _maintain_web_sessions(self) -> None:
        """Use new PINs, retry failed logins and renew day-old sessions."""
        self._check_pins()
        self._retry_logins()
        self._check_web_sessions()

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
        self._web_logins.sessions.pop(username, None)
        pin_file = self._pin_file(username)
        self._web_logins.pending_pins[username] = pin_file
        self._warn(f"[{username}] {exc}. Purchases paused until the PIN is written.")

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
            self._web_logins.retries.pop(username, None)
            self._wait_for_pin(username, exc)
            return
        except ConnectionRefusedError as exc:
            # The site rejected the credentials. Retrying the same password
            # can't help and repeated bad logins can lock the account.
            self._web_logins.retries.pop(username, None)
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
        self._web_logins.sessions[username] = session
        self._web_logins.retries.pop(username, None)
        self._info(f"[{username}] LOGIN OK{self._signed_in_as(username, login_name)}")

    def _schedule_login_retry(self, username: str, exc: Exception) -> float:
        """Record a failed login and return how long to wait before the next try."""
        _, failures = self._web_logins.retries.get(username, (0.0, 0))
        failures += 1
        delay = min(
            LOGIN_RETRY_BASE_SECONDS * 2 ** (failures - 1), LOGIN_RETRY_MAX_SECONDS
        )
        if isinstance(exc, WebRateLimited):
            delay = max(delay, exc.retry_after)
        self._web_logins.retries[username] = (time.monotonic() + delay, failures)
        return delay

    def _retry_logins(self) -> None:
        """Try again for accounts whose login failed, once their wait is over."""
        now = time.monotonic()
        for username, (retry_at, _) in list(self._web_logins.retries.items()):
            if now >= retry_at:
                self._login(username)

    def _check_pins(self) -> None:
        """Use any PIN written into a waiting account's PIN file, then delete the file."""
        for username, pin_file in list(self._web_logins.pending_pins.items()):
            if pin_file is None or not pin_file.exists():
                continue
            pin = pin_file.read_text(encoding="utf-8").strip()
            if not pin:
                continue
            pin_file.unlink()
            del self._web_logins.pending_pins[username]
            try:
                session, login_name = self._new_web_session(username, pin)
                self._web_logins.sessions[username] = session
                signed_in_as = self._signed_in_as(username, login_name)
                self._info(f"[{username}] LOGIN OK{signed_in_as} (PIN accepted)")
            except PinRequired as exc:
                self._wait_for_pin(username, exc)
            except Exception as exc:
                # Recreate the empty PIN file so a corrected PIN can be written.
                self._warn(f"[{username}] PIN login failed — {exc}")
                pin_file.touch(exist_ok=True)
                self._web_logins.pending_pins[username] = pin_file

    def _check_web_sessions(self) -> None:
        """Re-login any web session older than 24 hours."""
        for username, web_session in list(self._web_logins.sessions.items()):
            try:
                web_session.ensure_fresh_session()
            except PinRequired as exc:
                self._wait_for_pin(username, exc)
            except Exception as exc:
                self._warn(f"[{username}] 24h session refresh failed — {exc}")
