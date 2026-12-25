# crate_opener

Buys and opens each new official crate until you own one of everything in it.

## What It Does

- Watches the shop for new BrickPlanet crates. Crates that were already out when it first runs are ignored, and so are old ones that come back on sale
- Buys up to 50 at a time, then opens them all before buying more. The site opens at most 10 at once, so 50 crates take five openings
- Checks the crate's page before every purchase, and stops as soon as you own every reward
- Never spends more than `max-credits` on one crate. It also stops if the crate goes off sale, sells out, or you run out of credits
- Opens only the crates it bought. Any you already had stay unopened
- Saves its progress in `data/crate_opener.json`, so a restart picks up where it left off and still counts what was already spent
- Stops after 3 failures in a row, or right away if credits were spent but no crates showed up
- With `--dry-run`, it logs new crates without buying them

Rare rewards can take a lot of crates. An item with a 0.2% chance takes 500 on average, so the limit is often reached before the set is complete.

It buys through the website, so the account needs its `password` in `api_tokens`. It shares its login with item_sniper. If item_sniper buys every new item on the same account, it will also buy one of each new crate, which stays unopened and doesn't count toward the limit.

## Config

```yaml
- uuid: d11d1e6d-6b41-47ea-a3fa-84eee33bc2a9  # crate_opener
  enabled: true
  poll-interval: 6
  config:
    username: "Revolt"
    max-credits: 20000
    buy-quantity: 50
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `poll-interval` (top level) | float | `6` | Seconds between cycles. Each cycle does one purchase or one opening |
| `username` / `usernames` | string / list | *required* | Accounts to buy for. Each gets its own limit |
| `max-credits` | int | `20000` | Most credits to spend on one crate |
| `buy-quantity` | int | `50` | Crates per purchase, 1 to 50 |

## Files

| File | Purpose |
|------|---------|
| `bot.py` | `CrateOpenerBot` - finding crates, buying and opening |
| `page.py` | Reads rewards and ownership from a crate's page |
| `state.py` | Progress file |
| `models.py` | `CrateOpenerConfig`, `CrateRun` |
