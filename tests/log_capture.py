"""Collect a bot's log output in tests, whatever level it is logged at."""

from typing import Any

# Every BotBase method that writes a log line. Bots log failures with
# _warn/_error and actions with _log, so tests must capture all of them.
LOG_METHODS = ("_log", "_info", "_highlight", "_warn", "_error")


def capture_logs(bot: Any) -> list[str]:
    """Replace the bot's log methods with ones that append to a list."""
    lines: list[str] = []
    for name in LOG_METHODS:
        setattr(bot, name, lambda msg, *_: lines.append(msg))
    return lines
