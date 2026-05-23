# Polymarket Monitor

Watches Polymarket markets and sends Telegram alerts when prices move significantly.

---

## First-time setup (do this once)

**1. Install Python dependencies**
```bash
pip install -r requirements.txt
```

**2. Create your `.env` file**
```bash
cp .env.example .env
```
Then open `.env` in any text editor and fill in your Telegram credentials (see below).

**3. Set up Telegram**
- Message [@BotFather](https://t.me/botfather) on Telegram → follow the steps to create a bot → it gives you a `TELEGRAM_BOT_TOKEN`
- Message [@userinfobot](https://t.me/userinfobot) on Telegram → it gives you your `TELEGRAM_CHAT_ID`
- Paste both into your `.env` file

---

## Adding a market to watch

Just paste any Polymarket market URL:

```bash
python monitor.py --add "https://polymarket.com/event/some-event/will-this-happen"
```

It will:
1. Look up the market automatically
2. Show you the available outcomes (e.g. YES / NO)
3. Ask which one you want to track
4. Add it to `config.json`

You can run this as many times as you like to build up your watchlist.

---

## Running the monitor

```bash
python monitor.py
```

- Checks prices every 60 seconds (configurable)
- Sends a Telegram message if a price moves more than 5% since the last check
- Also writes everything to `monitor.log` so you can scroll back through history
- If your internet drops or an API call fails, it retries automatically rather than crashing

---

## Config reference (`config.json`)

```json
{
  "default_threshold_pct": 5,
  "poll_interval_seconds": 60,
  "markets": [
    {
      "token_id": "abc123...",
      "name": "Will X happen? (Yes)",
      "threshold_pct": 3,
      "alert_below": 0.15,
      "alert_above": 0.80
    }
  ]
}
```

| Field | What it does |
|---|---|
| `default_threshold_pct` | Alert if price moves ±this% from last reading (default: 5) |
| `poll_interval_seconds` | How often to check prices, in seconds (default: 60) |
| `token_id` | The market outcome ID — added automatically by `--add` |
| `name` | Human-readable label shown in alerts |
| `threshold_pct` | Per-market override for the default threshold |
| `alert_below` | Alert if price drops below this level (0.0–1.0) |
| `alert_above` | Alert if price rises above this level (0.0–1.0) |

- Bounds alerts (`alert_below` / `alert_above`) have a 1-hour cooldown to avoid spam
- Config reloads every poll, so you can add markets without restarting the script
- `state.json` is auto-generated — don't edit it. Delete it to reset all baselines.

---

## Keeping it running

Once you're happy with it, you want it running in the background continuously.

**Simple option — run in background on Mac/Linux:**
```bash
nohup python monitor.py &
```

**Better option — deploy to a free/cheap cloud server** so it keeps running even when your laptop is off. Railway and Render both work well. Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` as environment variables in their dashboard, and set the start command to `python monitor.py`.
