# item_sniper

Auto-buy new and restocked items from the BrickPlanet shop.

## What It Does

- Polls the item catalog every 2 seconds
- Detects brand-new items and restocks of sold-out rares
- Buys instantly using the cheapest currency (credits or bits)
- Claims free items, after checking they're still free
- Tries a skipped item again if its price changes
- Accounts buy one after another in the order you list them, so the first one gets the lower serial number
- Waits 5 seconds before each purchase unless `dev-mode: true` is set at the top of `config.yaml`
- Keeps each account's inventory loaded in the background, so checking what you own doesn't slow a purchase down
- Supports multiple accounts with per-user spending caps
- Round-robins GET requests across all configured accounts
- Buys through the website, so each account needs its `password` in `api_tokens`. It signs in with the account's current BrickPlanet name, so a config username that's just a label (e.g., after a rename) still works
- If a login fails because of a rate limit or a network error, it tries again after 2 minutes, then waits longer each time up to 15 minutes. A rejected password isn't retried; fix it in `config.yaml` and restart

## Config

```yaml
- uuid: 2a0b9214-7f29-41f2-b913-067ff45fc778   # item_sniper
  enabled: true
  poll-interval: 2               # seconds between cycles (omit for the default, 2)
  config:
    users:
      - username: "Revolt"
        rares-only: false        # false = buy ALL new items, true = rares only
        max-credits: 10000       # optional spending cap per item
        max-bits: 50000
      - username: "AltAccount"
        rares-only: true
    credit-to-bits-ratio: 50    # 1 credit = 50 bits (used to pick cheapest)
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `poll-interval` (top level) | float | `2` | Seconds between poll cycles |
| `users[].username` | string | *required* | BrickPlanet username (must have a token in `api_tokens`) |
| `users[].rares-only` | bool | `true` | Only buy rare/limited items |
| `users[].max-credits` | int | *none* | Max credits willing to spend per item |
| `users[].max-bits` | int | *none* | Max bits willing to spend per item |
| `credit-to-bits-ratio` | int | `50` | Conversion ratio for comparing currencies |

## Access

Requires membership in the [bp-tools authorization group](https://www.brickplanet.com/groups/2213) with **L2+** access.

## Files

| File | Purpose |
|------|---------|
| `bot.py` | `ItemSniperBot` - polling, detection, and buy logic |
| `models.py` | `ItemSniperConfig`, `ShopItem`, `UserSniperConfig` dataclasses |
| `__init__.py` | Plugin registration (`TOOL_NAME`, `BOT_CLASS`) |
