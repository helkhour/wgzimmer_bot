# WGZimmer Zurich Telegram Alert Bot

Personal bot that checks WGZimmer twice a day and sends you a Telegram alert when a room matches:

- Zürich Stadt
- max `700 CHF / month`
- start date on or after `2026-09-01`
- max `20 min` by public transport to Zürich HB

It stores already-sent listings in SQLite so you do not get duplicate alerts.

## Important note

WGZimmer sometimes returns Google reCAPTCHA pages. This bot does **not** bypass captchas or anti-bot protections. It performs low-frequency personal checks only. If the site blocks it, use the official WGZimmer app notifications or run the script manually.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Fill in `.env`:

```bash
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
```

## Telegram setup

### 1. Telegram bot token

Open Telegram and search for `@BotFather`.

Then send:

```text
/newbot
```

BotFather will ask for a bot name and username. At the end, it gives you a token that looks like:

```text
1234567890:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

That is your:

```bash
TELEGRAM_BOT_TOKEN=...
```

Telegram's official docs say bot tokens are created through BotFather with `/newbot`.

### 2. Telegram chat ID

After creating the bot:

1. Open your new bot in Telegram.
2. Press **Start** or send it any message like `hello`.
3. In your browser, open this URL, replacing the token:

```text
https://api.telegram.org/botYOUR_BOT_TOKEN/getUpdates
```

You will see JSON. Look for:

```json
"chat":{"id":123456789}
```

That number is your:

```bash
TELEGRAM_CHAT_ID=123456789
```

## Commute checks

The bot uses `transport.opendata.ch` to estimate public transport time to Zürich HB. No Google Maps API key is required.

## Test once

```bash
python wgzimmer_bot.py --once --debug
```

## Activate the bot with GitHub Actions

GitHub Actions can run the bot automatically without keeping your laptop on.

### 1. Add Telegram secrets in GitHub

Open your GitHub repository in the browser, then go to:

```text
Settings -> Secrets and variables -> Actions -> New repository secret
```

Add these two repository secrets:

```text
TELEGRAM_BOT_TOKEN
TELEGRAM_CHAT_ID
```

Use the values from the Telegram setup section above. Do not add these values directly to the workflow file or commit them to the repository.

### 2. Add the GitHub Actions workflow

Create this file:

```text
.github/workflows/wgzimmer-bot.yml
```

Use this workflow:

```yaml
name: WGZimmer Bot

on:
  schedule:
    - cron: "0 10,19 * * *" # 12:00 and 21:00 Zurich time during summer
  workflow_dispatch:

jobs:
  run-bot:
    runs-on: ubuntu-latest

    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - run: pip install -r requirements.txt

      - run: python wgzimmer_bot.py --once
        env:
          TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}
          MIN_START_DATE: "2026-09-01"
          MAX_RENT_CHF: "700"
          MAX_COMMUTE_MINUTES: "20"
```

GitHub cron schedules use UTC. The example above runs at `10:00` and `19:00` UTC, which is `12:00` and `21:00` in Zurich during summer time.

### 3. Define your filters

Set these values in the workflow under `env`:

```yaml
MIN_START_DATE: "2026-09-01"
MAX_RENT_CHF: "700"
MAX_COMMUTE_MINUTES: "20"
```

What each value means:

- `MIN_START_DATE`: earliest move-in date you want, in `YYYY-MM-DD` format.
- `MAX_RENT_CHF`: maximum monthly rent in CHF.
- `MAX_COMMUTE_MINUTES`: maximum public transport commute time to Zürich HB.

Example:

```yaml
MIN_START_DATE: "2026-10-01"
MAX_RENT_CHF: "900"
MAX_COMMUTE_MINUTES: "25"
```

### 4. Run it manually once

After committing the workflow file:

1. Open the repo on GitHub.
2. Go to **Actions**.
3. Click **WGZimmer Bot**.
4. Click **Run workflow**.

If the manual run works, the scheduled runs will happen automatically.

## Run continuously

```bash
python wgzimmer_bot.py
```

Default schedule: `07:30` and `19:30` Europe/Zurich time.

## Better: run via cron

For a small VPS, laptop, or Raspberry Pi, cron is simpler than keeping a long Python process alive:

```cron
30 7,19 * * * cd /path/to/wgzimmer_bot && .venv/bin/python wgzimmer_bot.py --once >> wgzimmer_bot.log 2>&1
```

## What happens when a listing has no address?

The bot skips it, because it cannot honestly verify the `less than 20 minutes to Zürich HB` constraint without an address or enough location detail.

## Files

- `wgzimmer_bot.py` — main bot
- `requirements.txt` — Python dependencies
- `.env.example` — config template
- `seen_listings.sqlite3` — created automatically when you run the bot
