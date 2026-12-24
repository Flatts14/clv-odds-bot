import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import requests

API_KEY = os.environ["ODDS_API_KEY"]
WEBHOOK_URL = os.environ["DISCORD_WEBHOOK_URL"]

# Multi-sport scanning (each sport uses 3 credits per run; comment out any sport to save credits)
SPORTS = [
    ("americanfootball_nfl", "NFL"),
    ("basketball_nba", "NBA"),
    ("icehockey_nhl", "NHL"),
]
MARKETS = "h2h,spreads,totals"
SHARP_BOOK = "pinnacle"

# Complete Maine legal online sportsbooks (DraftKings, Caesars) + exchanges
TARGET_BOOKS = {"draftkings", "williamhill_us", "prophetx", "kalshi", "polymarket"}
BOOKMAKERS = ",".join([SHARP_BOOK] + sorted(TARGET_BOOKS))

# Display names for cleaner Discord alerts
BOOK_LABELS = {
    "draftkings": "DraftKings",
    "williamhill_us": "Caesars",
    "prophetx": "ProphetX",
    "kalshi": "Kalshi",
    "polymarket": "Polymarket",
}

# Bankroll & Staking Settings
BANKROLL = 305.85           # Your Juice Reel Total Wallet
WIFE_BANKROLL = 200.00      # Queen Duck
WIFE_CODE_NAME = "Queen Duck"
KELLY_FRACTION = 0.50       # Half-Kelly
MAX_STAKE_PCT = 2.0         # 2.0% max cap ($6.12 you / $4.00 her)

# EV Thresholds (Taker Net EV%, after fees)
MIN_NET_EV_PERCENT = 1.0    # Full +EV alert floor
WATCHLIST_EV_PERCENT = 0.5  # Near-miss watchlist (0.5% to 0.99% Net EV)
MAX_NET_EV_PERCENT = 15.0   # Skip stale/live-line outliers over 15% EV

# Quality Filters
MAX_STALE_MINUTES = 15      # Ignore Pinnacle lines older than this
MAX_PINNACLE_HOLD = 0.045   # Ignore wide/illiquid Pinnacle markets (>4.5% hold)

# Exchange Taker Fee Coefficients
POLYMARKET_TAKER_COEFF = 0.05
EST_TZ = ZoneInfo("America/New_York")


def decimal_to_american(dec: float) -> str:
    if dec >= 2.0:
        return f"+{int(round((dec - 1.0) * 100))}"
    return f"{int(round(-100.0 / (dec - 1.0)))}"


def format_game_time_est(commence_time: str | None) -> str:
    """Formats ISO commence_time into 'Sun 1:00 PM EST'."""
    if not commence_time:
        return "TBD"
    try:
        dt = datetime.fromisoformat(commence_time.replace("Z", "+00:00")).astimezone(EST_TZ)
        return dt.strftime("%a %I:%M %p EST").replace(" 0", " ")
    except ValueError:
        return "TBD"


def is_market_fresh(market: dict, max_minutes: int = MAX_STALE_MINUTES) -> bool:
    """Returns False if market last_update timestamp is older than max_minutes."""
    ts = market.get("last_update")
    if not ts:
        return True
    try:
        updated = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        age_minutes = (datetime.now(timezone.utc) - updated).total_seconds() / 60.0
        return age_minutes <= max_minutes
    except ValueError:
        return True


def is_game_pregame(game: dict) -> bool:
    """Returns False if the game has already started."""
    ts = game.get("commence_time")
    if not ts:
        return True
    try:
        commence = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return commence > datetime.now(timezone.utc)
    except ValueError:
        return True


def devig_power(outcomes: list[dict]) -> dict:
    """
    Power devigging: solves sum(q_i^k) = 1 to correct favorite-longshot bias.
    Returns {(name, point): fair_prob} or {} if market is invalid/too wide.
    """
    implied = {}
    for o in outcomes:
        price = o.get("price")
        if not price or price <= 1.0:
            continue
        key = (o["name"], o.get("point"))
        implied[key] = 1.0 / price

    if len(implied) < 2:
        return {}

    total = sum(implied.values())
    hold = total - 1.0
    if total <= 1.0 or hold > MAX_PINNACLE_HOLD:
        return {}

    probs = list(implied.values())

    lo, hi = 1.0, 5.0
    for _ in range(50):
        mid = (lo + hi) / 2.0
        s = sum(p ** mid for p in probs)
        if s > 1.0:
            lo = mid
        else:
            hi = mid
    k = (lo + hi) / 2.0

    return {key: q ** k for key, q in implied.items()}


def calc_kelly_stake(fair_p: float, net_dec: float, bankroll: float) -> tuple[float, float]:
    """Returns (stake_dollars, pct_of_bankroll) using fractional Kelly, capped at MAX_STAKE_PCT."""
    b = net_dec - 1.0
    if b <= 0:
        return 0.0, 0.0
    full_kelly = (b * fair_p - (1.0 - fair_p)) / b
    if full_kelly <= 0:
        return 0.0, 0.0
    frac = min(full_kelly * KELLY_FRACTION, MAX_STAKE_PCT / 100.0)
    return bankroll * frac, frac * 100.0


def calc_fee_adjusted_ev(book_key: str, fair_p: float, book_dec: float) -> dict:
    """
    Taker-Only mode: calculates Gross EV% and exact Taker Net EV% after platform fees.
    """
    gross_ev = (fair_p * book_dec - 1.0) * 100.0
    p = 1.0 / book_dec

    if book_key == "kalshi":
        taker_fee = 0.07 * p * (1.0 - p)
        taker_dec = 1.0 / (p + taker_fee)
        taker_ev = (fair_p * taker_dec - 1.0) * 100.0
        return {
            "gross": gross_ev,
            "net": taker_ev,
            "sort_ev": taker_ev,
            "best_dec": taker_dec,
        }

    if book_key == "polymarket":
        taker_fee = POLYMARKET_TAKER_COEFF * p * (1.0 - p)
        taker_dec = 1.0 / (p + taker_fee)
        taker_ev = (fair_p * taker_dec - 1.0) * 100.0
        return {
            "gross": gross_ev,
            "net": taker_ev,
            "sort_ev": taker_ev,
            "best_dec": taker_dec,
        }

    if book_key == "prophetx":
        # 2% commission on net winnings only
        net_dec = 1.0 + (book_dec - 1.0) * 0.98
        net_ev = (fair_p * net_dec - 1.0) * 100.0
        return {
            "gross": gross_ev,
            "net": net_ev,
            "sort_ev": net_ev,
            "best_dec": net_dec,
        }

    # DraftKings, Caesars (williamhill_us), and standard sportsbooks (0% extra fee)
    return {
        "gross": gross_ev,
        "net": gross_ev,
        "sort_ev": gross_ev,
        "best_dec": book_dec,
    }


def find_ev_plays(game: dict, sport_label: str) -> tuple[list[tuple[float, str]], list[tuple[float, str]]]:
    if not is_game_pregame(game):
        return [], []

    books = {b["key"]: b for b in game.get("bookmakers", [])}
    if SHARP_BOOK not in books:
        return [], []

    sharp_markets = {m["key"]: m for m in books[SHARP_BOOK].get("markets", [])}
    matchup = f"{game['away_team']} @ {game['home_team']}"
    game_time = format_game_time_est(game.get("commence_time"))

    # Keep only the SINGLE BEST book per (sport, matchup, market, outcome, point)
    best_by_play: dict[tuple, dict] = {}

    for m_key in ("h2h", "spreads", "totals"):
        if m_key not in sharp_markets:
            continue

        sharp_mkt = sharp_markets[m_key]
        if not is_market_fresh(sharp_mkt):
            continue

        fair_probs = devig_power(sharp_mkt.get("outcomes", []))
        if not fair_probs:
            continue

        for book_key in sorted(TARGET_BOOKS):
            if book_key not in books:
                continue
            target_markets = {m["key"]: m for m in books[book_key].get("markets", [])}
            if m_key not in target_markets:
                continue

            for o in target_markets[m_key].get("outcomes", []):
                key = (o["name"], o.get("point"))
                if key not in fair_probs:
                    continue

                fair_p = fair_probs[key]
                book_dec = o.get("price")
                if not book_dec or book_dec <= 1.0:
                    continue

                ev = calc_fee_adjusted_ev(book_key, fair_p, book_dec)
                ev_pct = ev["sort_ev"]

                if ev_pct > MAX_NET_EV_PERCENT or ev_pct < WATCHLIST_EV_PERCENT:
                    continue

                play_id = (sport_label, matchup, m_key, o["name"], o.get("point"))
                existing = best_by_play.get(play_id)
                if existing is None or ev_pct > existing["ev_pct"]:
                    best_by_play[play_id] = {
                        "ev_pct": ev_pct,
                        "ev": ev,
                        "book_key": book_key,
                        "book_dec": book_dec,
                        "fair_p": fair_p,
                        "m_key": m_key,
                        "name": o["name"],
                        "point": o.get("point"),
                    }

    alerts = []
    watchlist = []

    for play_id, p in best_by_play.items():
        ev_pct = p["ev_pct"]
        ev = p["ev"]
        book_key = p["book_key"]
        book_label = BOOK_LABELS.get(book_key, book_key)
        book_dec = p["book_dec"]
        fair_p = p["fair_p"]
        fair_dec = 1.0 / fair_p
        m_key = p["m_key"]
        point = p["point"]
        point_str = f" {point:+g}" if isinstance(point, (int, float)) else ""

        if ev_pct >= MIN_NET_EV_PERCENT:
            my_stake, my_pct = calc_kelly_stake(fair_p, ev["best_dec"], BANKROLL)
            wife_stake, wife_pct = calc_kelly_stake(fair_p, ev["best_dec"], WIFE_BANKROLL)

            if book_key == "prophetx":
                ev_label = "Net (after 2%)"
            elif book_key in ("kalshi", "polymarket"):
                ev_label = "Taker Net"
            else:
                ev_label = "Net"

            text = (
                f"🎯 **{ev_pct:+.2f}% {ev_label} EV** | **[{sport_label}]** {matchup} ({game_time})\n"
                f"• **{m_key.upper()}:** {p['name']}{point_str} @ **{decimal_to_american(book_dec)}** ({book_label})\n"
                f"• **Pinnacle Fair (Power):** {decimal_to_american(fair_dec)} ({fair_p * 100:.1f}%)\n"
                f"• **Gross:** {ev['gross']:+.2f}% | **{ev_label}:** **{ev['net']:+.2f}%**\n"
                f"• **½ Kelly:** You **${my_stake:.2f}** ({my_pct:.2f}%) | {WIFE_CODE_NAME} **${wife_stake:.2f}** ({wife_pct:.2f}%)"
            )
            alerts.append((ev_pct, text))
        else:
            wl_text = (
                f"• **+{ev_pct:.2f}%** | **[{sport_label}]** {matchup} ({game_time}) — {m_key.upper()} "
                f"{p['name']}{point_str} @ **{decimal_to_american(book_dec)}** ({book_label}) "
                f"[Fair: {decimal_to_american(fair_dec)}]"
            )
            watchlist.append((ev_pct, wl_text))

    return alerts, watchlist


def send_discord_message(content: str) -> None:
    chunk = ""
    for block in content.split("\n\n"):
        if len(chunk) + len(block) + 2 > 1900:
            requests.post(
                WEBHOOK_URL,
                json={"content": chunk, "flags": 4},
                timeout=15,
            ).raise_for_status()
            chunk = block
        else:
            chunk = f"{chunk}\n\n{block}" if chunk else block
    if chunk:
        requests.post(
            WEBHOOK_URL,
            json={"content": chunk, "flags": 4},
            timeout=15,
        ).raise_for_status()


def main():
    all_alerts = []
    all_watchlist = []
    remaining = "?"
    total_cost = 0

    for sport_key, sport_label in SPORTS:
        url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds/"
        params = {
            "apiKey": API_KEY,
            "bookmakers": BOOKMAKERS,
            "markets": MARKETS,
            "oddsFormat": "decimal",
        }
        resp = requests.get(url, params=params, timeout=20)
        resp.raise_for_status()
        games = resp.json()

        remaining = resp.headers.get("x-requests-remaining", remaining)
        last_cost = resp.headers.get("x-requests-last", "0")
        try:
            total_cost += int(last_cost)
        except ValueError:
            pass

        for game in games:
            alerts, watchlist = find_ev_plays(game, sport_label)
            all_alerts.extend(alerts)
            all_watchlist.extend(watchlist)

    footer = f"_API Credits Remaining: {remaining} (This scan: {total_cost})_"

    all_alerts.sort(key=lambda x: x[0], reverse=True)
    all_watchlist.sort(key=lambda x: x[0], reverse=True)

    alert_texts = [text for _, text in all_alerts]
    watchlist_texts = [text for _, text in all_watchlist[:5]]

    if alert_texts:
        header = (
            f"📊 **Pinnacle Power +EV Scan ({len(alert_texts)} play(s) "
            f"between +{MIN_NET_EV_PERCENT:.1f}% and +{MAX_NET_EV_PERCENT:.1f}% Taker Net EV)**"
        )
        msg = header + "\n\n" + "\n\n".join(alert_texts)
        if watchlist_texts:
            msg += (
                f"\n\n👀 **Watchlist ({WATCHLIST_EV_PERCENT:.1f}%–{MIN_NET_EV_PERCENT - 0.01:.2f}% Net EV):**\n"
                + "\n".join(watchlist_texts)
            )
        msg += "\n\n" + footer
        send_discord_message(msg)
    elif watchlist_texts:
        msg = (
            f"👀 **Watchlist Only (0 full alerts ≥ +{MIN_NET_EV_PERCENT:.1f}%, "
            f"top near-misses {WATCHLIST_EV_PERCENT:.1f}%–{MIN_NET_EV_PERCENT - 0.01:.2f}% Net EV):**\n"
            + "\n".join(watchlist_texts)
            + "\n\n"
            + footer
        )
        send_discord_message(msg)
    else:
        send_discord_message(
            f"No +EV plays found between {MIN_NET_EV_PERCENT:.1f}% and {MAX_NET_EV_PERCENT:.1f}% "
            f"(or watchlist ≥ {WATCHLIST_EV_PERCENT:.1f}%) on this scan.\n\n{footer}"
        )


if __name__ == "__main__":
    main()
