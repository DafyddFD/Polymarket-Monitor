"""
Polymarket price monitor.
Polls configured markets and sends Telegram alerts on significant price moves.

Usage:
  python monitor.py                        # run the monitor
  python monitor.py --add <polymarket_url> # add a new market from a URL
"""

import json
import time
import os
import sys
import argparse
import logging
import requests
from datetime import datetime, timezone
from urllib.parse import urlparse
from dotenv import load_dotenv

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
CONFIG_FILE = "config.json"
STATE_FILE = "state.json"
LOG_FILE = "monitor.log"

# How long to suppress a repeated bounds alert (seconds)
BOUNDS_ALERT_COOLDOWN = 3600  # 1 hour

# How many consecutive poll errors before pausing for 5 minutes
ERROR_PAUSE_THRESHOLD = 5


# ---------------------------------------------------------------------------
# Logging — writes to both terminal and monitor.log
# ---------------------------------------------------------------------------

def setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[
            logging.FileHandler(LOG_FILE),
            logging.StreamHandler(sys.stdout),
        ],
    )

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Config / state
# ---------------------------------------------------------------------------

def load_config():
    with open(CONFIG_FILE) as f:
        return json.load(f)


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def get_market_state(state, token_id):
    if token_id not in state:
        state[token_id] = {
            "last_price": None,
            "bounds_alerted": {"low": None, "high": None},
        }
    return state[token_id]


# ---------------------------------------------------------------------------
# URL → token_id lookup
# ---------------------------------------------------------------------------

def _parse_json_field(value):
    """Gamma API returns some fields as JSON strings — handle both cases."""
    if isinstance(value, list):
        return value
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return []


def slug_from_url(url):
    """
    Extract the market slug from a Polymarket URL.
    e.g. https://polymarket.com/event/some-event/will-this-happen  →  will-this-happen
    """
    path = urlparse(url).path.rstrip("/")
    parts = [p for p in path.split("/") if p]
    if not parts:
        raise ValueError("Could not parse a slug from that URL.")
    return parts[-1]


def lookup_market_by_slug(slug):
    """Call the Polymarket Gamma API to get market info for a slug."""
    url = f"https://gamma-api.polymarket.com/markets?slug={slug}"
    r = requests.get(url, timeout=10)
    r.raise_for_status()
    data = r.json()
    if not data:
        raise ValueError(f"No market found for slug: '{slug}'")
    return data[0]


def add_market_from_url(url):
    """
    Interactive helper: paste any Polymarket market URL and this will:
    1. Find the market on Polymarket
    2. Show you the outcomes (e.g. YES / NO)
    3. Ask which outcome you want to track
    4. Add it to config.json
    """
    print(f"\nLooking up market...")

    try:
        slug = slug_from_url(url)
        print(f"  Slug detected: {slug}")
        market_data = lookup_market_by_slug(slug)
    except Exception as e:
        print(f"\n  Could not find market: {e}")
        print("  Make sure the URL is a specific market page (not an event overview).")
        sys.exit(1)

    question = market_data.get("question", "Unknown question")
    token_ids = _parse_json_field(market_data.get("clobTokenIds", "[]"))
    outcomes = _parse_json_field(market_data.get("outcomes", '["Yes", "No"]'))

    if not token_ids:
        print("\n  No token IDs found for this market. It may not be tradeable yet.")
        sys.exit(1)

    print(f"\n  Market: {question}")
    print(f"  Outcomes:")
    for i, (outcome, token_id) in enumerate(zip(outcomes, token_ids)):
        print(f"    [{i}] {outcome}  (id: {token_id[:20]}...)")

    # If only one outcome, pick it automatically
    if len(token_ids) == 1:
        chosen_idx = 0
    else:
        choice = input(
            f"\n  Which outcome to track? Enter 0 for '{outcomes[0]}', 1 for '{outcomes[1]}': "
        ).strip()
        try:
            chosen_idx = int(choice)
            if chosen_idx not in range(len(token_ids)):
                raise ValueError
        except ValueError:
            print("  Invalid choice. Exiting.")
            sys.exit(1)

    token_id = token_ids[chosen_idx]
    outcome_label = outcomes[chosen_idx] if chosen_idx < len(outcomes) else "Yes"
    name = f"{question} ({outcome_label})"

    # Load (or create) config.json
    try:
        config = load_config()
    except FileNotFoundError:
        config = {"default_threshold_pct": 5, "poll_interval_seconds": 60, "markets": []}

    # Skip duplicates
    for existing in config.get("markets", []):
        if existing.get("token_id") == token_id:
            print(f"\n  Already in your watchlist: {existing.get('name', token_id)}")
            return

    config.setdefault("markets", []).append({"token_id": token_id, "name": name})

    with open(CONFIG_FILE, "w") as f:
        json.dump(config, f, indent=2)

    print(f"\n  Added to config.json:")
    print(f"    Name:     {name}")
    print(f"    token_id: {token_id}")
    print(f"\n  Run `python monitor.py` to start (or restart) monitoring.")


# ---------------------------------------------------------------------------
# Polymarket price API
# ---------------------------------------------------------------------------

def fetch_midpoint(token_id):
    url = f"https://clob.polymarket.com/midpoint?token_id={token_id}"
    r = requests.get(url, timeout=10)
    r.raise_for_status()
    return float(r.json()["mid"])


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def send_telegram(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.info("  [dry run] Would have sent: %s", message)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"},
            timeout=10,
        )
        r.raise_for_status()
    except Exception as e:
        log.warning("  Telegram send failed: %s", e)


# ---------------------------------------------------------------------------
# Alert logic
# ---------------------------------------------------------------------------

def now_ts():
    return datetime.now(timezone.utc).timestamp()


def check_market(market, market_state, default_threshold_pct):
    token_id = market["token_id"]
    name = market.get("name", token_id[:12] + "...")
    threshold_pct = market.get("threshold_pct", default_threshold_pct)

    try:
        price = fetch_midpoint(token_id)
    except Exception as e:
        log.warning("  [%s] Price fetch failed: %s", name, e)
        return None

    last_price = market_state.get("last_price")

    # % movement alert
    if last_price is not None:
        pct_change = (price - last_price) / last_price * 100
        if abs(pct_change) >= threshold_pct:
            direction = "📈" if pct_change > 0 else "📉"
            msg = (
                f"{direction} <b>{name}</b>\n"
                f"Moved <b>{pct_change:+.1f}%</b> "
                f"({last_price:.3f} → {price:.3f})\n"
                f"<i>{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</i>"
            )
            log.info("  ALERT  %s  %+.1f%%  (%.3f → %.3f)", name, pct_change, last_price, price)
            send_telegram(msg)
        else:
            log.info("  %s  %.4f  (Δ%+.2f%% — no trigger)", name, price, pct_change)
    else:
        log.info("  %s  %.4f  (first reading)", name, price)

    # Bounds alerts (with cooldown so they don't spam)
    alert_below = market.get("alert_below")
    alert_above = market.get("alert_above")
    bounds_alerted = market_state.setdefault("bounds_alerted", {"low": None, "high": None})
    now = now_ts()

    if alert_below is not None and price < alert_below:
        last_sent = bounds_alerted.get("low")
        if last_sent is None or (now - last_sent) > BOUNDS_ALERT_COOLDOWN:
            msg = (
                f"⚠️ <b>{name}</b> crossed below {alert_below}\n"
                f"Price now <b>{price:.4f}</b>\n"
                f"<i>{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</i>"
            )
            send_telegram(msg)
            bounds_alerted["low"] = now
            log.info("  ALERT  %s  below %.4f", name, alert_below)
    else:
        bounds_alerted["low"] = None  # reset when price is back in range

    if alert_above is not None and price > alert_above:
        last_sent = bounds_alerted.get("high")
        if last_sent is None or (now - last_sent) > BOUNDS_ALERT_COOLDOWN:
            msg = (
                f"⚠️ <b>{name}</b> crossed above {alert_above}\n"
                f"Price now <b>{price:.4f}</b>\n"
                f"<i>{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</i>"
            )
            send_telegram(msg)
            bounds_alerted["high"] = now
            log.info("  ALERT  %s  above %.4f", name, alert_above)
    else:
        bounds_alerted["high"] = None

    market_state["last_price"] = price
    return price


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def poll_once():
    """Run a single round of checks across all configured markets."""
    try:
        config = load_config()
    except FileNotFoundError:
        log.error("config.json not found. Add a market first:")
        log.error("  python monitor.py --add <polymarket_url>")
        sys.exit(1)
    except Exception as e:
        log.error("Failed to load config.json: %s", e)
        sys.exit(1)

    markets = config.get("markets", [])
    default_threshold = config.get("default_threshold_pct", 5)

    if not markets:
        log.warning("No markets in config.json. Add one with:")
        log.warning("  python monitor.py --add <polymarket_url>")
        return

    log.info("--- Poll (%d market%s) ---", len(markets), "s" if len(markets) != 1 else "")
    state = load_state()

    consecutive_errors = 0
    for market in markets:
        token_id = market.get("token_id", "")
        if not token_id or token_id.startswith("REPLACE_WITH"):
            log.warning("  Skipping market with placeholder token_id: %s", market.get("name", "?"))
            continue
        market_state = get_market_state(state, token_id)
        try:
            check_market(market, market_state, default_threshold)
        except Exception as e:
            log.error("  Unexpected error for %s: %s", market.get("name", token_id), e)
            consecutive_errors += 1

    save_state(state)

    if consecutive_errors >= ERROR_PAUSE_THRESHOLD:
        log.warning("%d markets failed this poll — check your config or network.", consecutive_errors)


def main():
    setup_logging()
    log.info("Polymarket Monitor starting")
    log.info("  Config:   %s", CONFIG_FILE)
    log.info("  State:    %s", STATE_FILE)
    log.info("  Log:      %s", LOG_FILE)
    log.info("  Telegram: %s", "configured" if TELEGRAM_BOT_TOKEN else "NOT configured (dry run — alerts will print here instead)")
    log.info("")

    while True:
        poll_once()
        try:
            interval = load_config().get("poll_interval_seconds", 60)
        except Exception:
            interval = 60
        time.sleep(interval)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Polymarket price monitor",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  python monitor.py                          # start monitoring\n"
            "  python monitor.py --add <polymarket_url>  # add a new market\n"
        ),
    )
    parser.add_argument(
        "--add",
        metavar="URL",
        help="Add a market to your watchlist from a Polymarket URL",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single poll and exit (used by GitHub Actions)",
    )
    args = parser.parse_args()

    if args.add:
        add_market_from_url(args.add)
    elif args.once:
        setup_logging()
        poll_once()
    else:
        main()
