# bp-tools

An extensible automation framework for [BrickPlanet](https://www.brickplanet.com). Build, configure, and run multiple bots from a single unified runner, each as its own self-contained plugin.

## Architecture

```
bp_tools/
├── core/               # framework engine
│   ├── api.py          # rate-limited API client
│   ├── config.py       # YAML config loader
│   ├── contracts.py    # BotBase ABC - implement update() + execute()
│   ├── runner.py       # discovery, scheduling, lifecycle
│   └── utils.py        # shared utilities
└── tools/              # drop-in bot plugins
    └── item_sniper/    # sample bot - auto-buy new shop items
```

The framework handles discovery, authentication, per-user API clients, rate limiting, and a cooperative polling loop. You write a bot - the framework runs it.

## Getting Started

### Prerequisites

- Python 3.12+
- A BrickPlanet API token ([Settings → API Tokens](https://www.brickplanet.com/account/settings))
- Membership in the [bp-tools authorization group](https://www.brickplanet.com/groups/2213) with **L2+ access** - request it in the group wall, DM **Revolt** on Discord (`Revolt8500`), or... learn Python and modify as you please! The code is open-source after all, lol.

### Installation

```bash
git clone https://github.com/AndyAnderson8/bp-tools.git
cd bp-tools
python -m venv .venv
.venv/Scripts/activate      # Windows
# source .venv/bin/activate  # macOS/Linux
pip install .
```

### Configuration

Copy the example config and fill in your tokens:

```yaml
# config.yaml
api_tokens:
  - username: "YourUsername"        # used by tools that reference this name
    token: "your_api_token_here"
    password: "..."                 # optional: needed for item_sniper web purchases
    2fa-pin: "123456"               # optional: one-time email PIN if the account has 2FA

# Optional: only these accounts receive round-robin catalog/public GET requests.
# Omit to rotate across every configured API account.
read-usernames:
  - "ScraperAccount"

tools:
  - uuid: 2a0b9214-7f29-41f2-b913-067ff45fc778   # item_sniper (see table below)
    enabled: true
    poll-interval: 2                # seconds; omit to use the bot's default
    config:
      users:
        - username: "YourUsername"
          rares-only: true          # only buy rare/limited items
          # max-credits: 10000      # optional per-item spending cap
          # max-bits: 50000
      credit-to-bits-ratio: 50      # used to pick the cheapest currency

dev-mode: false                     # true = skip the sniper's role-restriction wait
```

**Rules**

- Every tool entry needs a `uuid`. The table below lists them.
- A tool names its accounts with `username: X` (one account), `usernames: [X, Y]`,
  or, for item_sniper, `users:` with per-account settings.
- `poll-interval` is optional; when it's omitted the bot's built-in interval is used.
- A tool with an invalid config is skipped with a message. The other tools still start.
- `read-usernames` optionally limits round-robin shared/catalog GET traffic to a
  dedicated account pool. Account-specific reads (such as `/me` and inventory) stay
  on the account they belong to.
  Mutations still use their configured target account. If omitted, shared GETs rotate
  across every configured API account.

| Tool | UUID |
|------|------|
| item_sniper | `2a0b9214-7f29-41f2-b913-067ff45fc778` |
| trade_currency | `121ce010-69e4-41c0-84af-0aac360b32df` |
| rare_snagger | `8e61f94d-9ac5-4ca9-b1d9-ef60f0aa6a05` |
| rare_offerer | `a3c2e7f1-5b8d-4f9a-b6e2-d9f1a4c8e3b7` |
| network_trades | `b74aa307-f286-4dae-801c-43aaf6f5ab4a` |
| crate_opener | `d11d1e6d-6b41-47ea-a3fa-84eee33bc2a9` |

### Proxies

To keep your own IP out of it, list proxies under `proxies`. Every request, both API calls and the sniper's website purchases, then goes through the next proxy in turn. Nothing is sent directly from your IP:

```yaml
proxies:
  enabled: true              # optional; false turns proxies off without deleting them
  type: http                 # http (default), https, socks5 or socks5h
  username: "proxy_login"    # used for every server below that has no login of its own
  password: "proxy_password"
  servers:
    - "1.2.3.4:10150"
    - "1.2.3.4:10149:other_login:other_password"
    - "socks5://login:password@5.6.7.8:1080"
```

At startup each proxy is checked once. A proxy that doesn't work is skipped. If none of them work, bp-tools doesn't start, rather than falling back to your own IP. While running, a proxy that can't be reached is skipped for a minute and the request goes to the next one. A request that reached a proxy but then failed isn't resent, so a purchase is never sent twice.

To test the proxies without starting the bots (this works even with `enabled: false`):

```bash
python -m bp_tools --config config.yaml --check-proxies
```

Proxy passwords never appear in the log.

### Running

```bash
python -m bp_tools --config config.yaml
```

**Options:**

| Flag | Description |
|------|-------------|
| `--config PATH` | Path to `config.yaml` (default: `./config.yaml`) |
| `--sleep N` | Seconds between polling cycles (default: `0.1`) |
| `--dry-run` | Print mutating requests instead of sending them |
| `--list` | List enabled tools and exit |
| `--check-proxies` | Test every proxy in the config and exit |
| `--tui` | Full-screen terminal UI: toggle bots with `space`, quit with `q` (needs `pip install .[tui]`) |

### Docker / Unraid

Docker is optional; the Python installation above still works. The image includes Python and runs the standard CLI. It needs no published ports.

1. Create a persistent config directory and copy the example into it:

   ```bash
   mkdir -p docker-config
   cp config.yaml docker-config/config.yaml
   ```

2. Edit `docker-config/config.yaml` with your API tokens and bot settings. Keep this directory private: it also holds SQLite caches and trusted-device session cookies under `data/`.
3. Build and start from the repository directory:

   ```bash
   docker compose up -d --build
   docker compose logs -f
   ```

The container reads `/config/config.yaml` and writes its state under `/config/data`. Edit the host config file and run `docker compose restart` to apply changes. To update the code, pull the repository and run `docker compose up -d --build` again. Use `docker compose down` to stop it; the config directory remains on the host.

On Unraid, set `BP_TOOLS_CONFIG_DIR=/mnt/user/appdata/bp-tools` in a `.env` file beside `compose.yaml`, put your `config.yaml` in that directory, then run the same Compose commands from an Unraid terminal or a Compose manager. The container runs as UID 99 and GID 100 by default (Unraid's `nobody:users`); ensure that account can write to the appdata directory. If your host uses different ownership, set `PUID` and `PGID` in the same `.env` file. No separate Python container or network port is needed.

To use Unraid's **Add Container** screen instead, first build the image with `docker build -t bp-tools:local .`, set **Repository** to `bp-tools:local`, and add a path mapping from `/mnt/user/appdata/bp-tools` to `/config`. Keep the default command and set the container user to `99:100`.

## Tests

```bash
pip install .[dev]
pytest
```

## Writing Your Own Bot

Create a new package under `bp_tools/tools/`:

```
bp_tools/tools/my_bot/
├── __init__.py     # TOOL_NAME, TOOL_UUID, BOT_CLASS
├── bot.py          # your bot class
└── models.py       # config dataclass
```

**`__init__.py`** - register your bot:

```python
from .bot import MyBot

TOOL_NAME = "my_bot"
TOOL_UUID = "generate-a-uuid-here"
TOOL_VERSION = "1.0.0"
BOT_CLASS = MyBot
```

**`bot.py`** - implement the contract:

```python
from bp_tools.core.contracts import BotBase
from .models import MyConfig

class MyBot(BotBase[MyConfig]):
    name = "my_bot"
    CONFIG_CLASS = MyConfig
    poll_interval = 5.0  # seconds between cycles

    def update(self) -> None:
        """Fetch latest state (read-only)."""
        ...

    def execute(self) -> None:
        """Act on what update() found."""
        ...
```

**`models.py`** - parse your config section:

```python
from dataclasses import dataclass
from typing import Any
from bp_tools.core.contracts import BotConfigBase

@dataclass(frozen=True, slots=True)
class MyConfig(BotConfigBase):
    username: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "MyConfig":
        return cls(username=raw["username"])
```

Add an entry in `config.yaml` under `tools:` and the runner picks it up automatically - zero framework changes needed.

## Rate Limiting

The framework ships with a tiered rate limiter configured via `rate_limits.yaml`. It supports per-route tier assignment with glob patterns and sliding-window enforcement. If no file is found, sensible defaults are used.

## Included Bots

| Bot | Description | README |
|-----|-------------|--------|
| `item_sniper` | Auto-buy new and restocked shop items | [README](bp_tools/tools/item_sniper/README.md) |
| `trade_currency` | Place currency exchange orders between bits and credits | [README](bp_tools/tools/trade_currency/README.md) |
| `rare_snagger` | Buy rares listed far below their value | [README](bp_tools/tools/rare_snagger/README.md) |
| `rare_offerer` | Send low credit offers on rares | [README](bp_tools/tools/rare_offerer/README.md) |
| `network_trades` | Accept trades sent between your own accounts | [README](bp_tools/tools/network_trades/README.md) |
| `crate_opener` | Buy and open new crates until you own every item | [README](bp_tools/tools/crate_opener/README.md) |

## Contributing

Contributions are welcome! Whether it's a new bot, a framework improvement, or a bug fix - open a PR or reach out on Discord.

Some ideas:
- New bot plugins (trading, inventory management, analytics)
- Proxy / session rotation support
- Webhook notifications (Discord, Telegram)
- Web dashboard for monitoring active bots

## Disclaimer

Use responsibly. Respect BrickPlanet's terms of service. The authors are not responsible for any actions taken against your account.

## License

[MIT](LICENSE)
