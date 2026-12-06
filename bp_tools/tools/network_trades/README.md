# network_trades

Accepts trades sent between your own accounts, so moving items from one account to another only takes sending the trade.

## What It Does

- Every poll, reads the pending trades of each account in `usernames`
- Accepts a trade when another account in the list sent it, in either direction
- Leaves every other trade alone, so offers from other players still wait for you
- Matches accounts by the user ID behind each API token, not by name, so a renamed account still counts and a player with a lookalike name doesn't
- If an accept fails (e.g., an item changed or trading is down for maintenance), it waits 10 minutes before trying that trade again
- With `--dry-run`, it logs `Would accept ...` instead of accepting

Any account in the list can take items from any other account in the list just by sending a trade, so only list accounts you control.

## Config

```yaml
- uuid: b74aa307-f286-4dae-801c-43aaf6f5ab4a  # network_trades
  enabled: true
  poll-interval: 30
  config:
    usernames:
      - "YourUsername"
      - "AltAccount"
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `usernames` | list of strings | *required* | The accounts that trade with each other, at least two. Each needs an entry in `api_tokens`. |
| `poll-interval` | float | `30` | Seconds between checks |

## Moving Items

Send a trade from one listed account to another on BrickPlanet as usual. The receiving account accepts it on the next check. The site needs at least one item on each side of a trade, so ask for a cheap rare back and bounce that same item between accounts each time.

## Files

| File | Purpose |
|------|---------|
| `bot.py` | `NetworkTradesBot`, which finds and accepts the trades |
| `models.py` | `NetworkTradesConfig` dataclass |
| `constants.py` | Retry wait and page limit |
| `__init__.py` | Plugin registration |
