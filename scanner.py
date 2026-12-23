import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import requests

API_KEY = os.environ["ODDS_API_KEY"]
WEBHOOK_URL = os.environ["DISCORD_WEBHOOK_URL"]

MARKETS = "h2h,spreads,totals"
SHARP_BOOK = "pinnacle"
TARGET_BOOKS = {"draftkings", "prophetx", "kalshi", "polymarket"}
BOOKMAKERS = ",".join([SHARP_BOOK] + sorted(TARGET_BOOKS))

# Bankroll & Staking Settings
BANKROLL = 305.85              # Your bankroll (Total Wallet from Juice Reel)
WIFE_BANKROLL = 200.00         # Her bankroll
WIFE_CODE_NAME = "Queen Duck"  # Her syndicate code name
KELLY_FRACTION = 0.50          # Half-Kelly for bankroll protection
MAX_STAKE_PCT = 2.0            # Cap any single alert at 2.0% of bankroll
MIN_NET_EV_PERCENT = 2.2       # Minimum TAKER Net EV% (after fees) to alert
MAX_NET_EV_PERCENT = 15.0   # Skip stale/live-line outliers over 15% EV
# Quality Filters
MAX_STALE_MINUTES = 15         # Ignore Pinnacle lines older than this
MAX_PINNACLE_HOLD = 0.045      # Ignore wide/illiquid Pinnacle markets (>4.5% hold)

# Polymarket taker fee coefficient:
# 0.05 = International sports/NFL, 0.0695 = Polymarket US API baseline
POLYMARKET_TAKER_COEFF = 0.05


def get_scheduled_sports() -> tuple[list[str], str]:
    """
    Returns (list_of_sport_keys, window_label) based on current EST day & hour.
    - Morning window (before 12 PM EST):
      Daily NBA/NHL + Fri/Sat/Sun NFL & EPL Soccer.
    - Afternoon window (12 PM EST or later):
      NBA & NHL only (catches injury reports & goalie confirmations).
    """
    now_est = datetime.now(ZoneInfo("America/New_York"))
    weekday = now_est.weekday()  # 0=Mon ... 4=Fri, 5=Sat, 6=Sun
    is_morning = now_est.hour < 12

    sports = [
        "basketball_nba",
        "icehockey_nhl",
        "basketball_ncaab",
        "americanfootball_ncaaf",
    ]

    if is_morning:
        window = "Morning Opener Scan"
    else:
        window = "Afternoon Pre-Lock Scan"

    if weekday in (1, 3, 4, 5, 6):  # Tue, Thu, Fri, Sat, Sun
            sports.append("americanfootball_nfl")
    if weekday in (1, 2, 5, 6):     # Tue, Wed, Sat, Sun
            sports.append("soccer_epl")

    return sports, f"{window} ({now_est.strftime('%a %I:%M %p EST')})"   

def decimal_to_american(dec: float) -> str:
    if dec >= 2.0:
        return f"+{int(round((dec - 1.0) * 100))}"
    return f"{int(round(-100.0 / (dec - 1.0)))}"


def is_market_fresh(market: dict, max_minutes: int = MAX_STALE_MINUTES) -> bool:
    ts = market.get("last_update")
    if not ts:
        return True
    try:
        updated = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        age_minutes = (datetime.now(timezone.utc) - updated).total_seconds() / 60.0
        return age_minutes <= max_minutes
    except ValueError:
        return True


def devig_power(outcomes: list[dict]) -> dict:
    """Power devigging: solves sum(q_i^k) = 1 to correct favorite-longshot bias."""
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


def calc_kelly_stake(fair_p: float, net_dec: float) -> tuple[float, float]:
    b = net_dec - 1.0
    if b <= 0:
        return 0.0, 0.0
    full_kelly = (b * fair_p - (1.0 - fair_p)) / b
    if full_kelly <= 0:
        return 0.0, 0.0
    frac = min(full_kelly * KELLY_FRACTION, MAX_STAKE_PCT / 100.0)
    return BANKROLL * frac, frac * 100.0


def calc_taker_ev(book_key: str, fair_p: float, book_dec: float) -> dict:
    """
    Calculates Gross EV% and exact TAKER Net EV% after platform fees.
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
            "net_dec": taker_dec,
            "fee_label": "Taker Net",
        }

    if book_key == "polymarket":
        taker_fee = POLYMARKET_TAKER_COEFF * p * (1.0 - p)
        taker_dec = 1.0 / (p + taker_fee)
        taker_ev = (fair_p * taker_dec - 1.0) * 100.0
        return {
            "gross": gross_ev,
            "net": taker_ev,
            "net_dec": taker_dec,
            "fee_label": "Taker Net",
        }

    if book_key == "prophetx":
        # 2% commission on net winnings only
        net_dec = 1.0 + (book_dec - 1.0) * 0.98
        net_ev = (fair_p * net_dec - 1.0) * 100.0
        return {
            "gross": gross_ev,
            "net": net_ev,
            "net_dec": net_dec,
            "fee_label": "Net (after 2%)",
        }

    # DraftKings / standard sportsbook (vig baked into posted line)
    return {
        "gross": gross_ev,
        "net": gross_ev,
        "net_dec": book_dec,
        "fee_label": "Net",
    }


def find_ev_plays(game: dict, sport_label: str) -> list[tuple[float, str]]:
    commence_str = game.get("commence_time")
    if commence_str:
        commence_dt = datetime.fromisoformat(commence_str.replace("Z", "+00:00"))
        if commence_dt <= datetime.now(timezone.utc):
            return []
    books = {b["key"]: b for b in game.get("bookmakers", [])}
    if SHARP_BOOK not in books:
        return []

    sharp_markets = {m["key"]: m for m in books[SHARP_BOOK].get("markets", [])}
    matchup = f"{game['away_team']} @ {game['home_team']}"
    plays = []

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
            target_book = books[book_key]
            target_markets = {m["key"]: m for m in target_book.get("markets", [])}
            if m_key not in target_markets:
                continue

            book_link = target_book.get("link")
            mkt_link = target_markets[m_key].get("link")

            for o in target_markets[m_key].get("outcomes", []):
                key = (o["name"], o.get("point"))
                if key not in fair_probs:
                    continue

                fair_p = fair_probs[key]
                book_dec = o.get("price")
                if not book_dec or book_dec <= 1.0:
                    continue

                ev = calc_taker_ev(book_key, fair_p, book_dec)
                if MIN_NET_EV_PERCENT <= ev["net"] <= MAX_NET_EV_PERCENT:
                    fair_dec = 1.0 / fair_p
                    point = o.get("point")
                    point_str = f" {point:+g}" if isinstance(point, (int, float)) else ""
                    stake, pct = calc_kelly_stake(fair_p, ev["net_dec"])
                    wife_stake = WIFE_BANKROLL * (pct / 100.0)

                    link = o.get("link") or mkt_link or book_link
                    book_display = f"[`{book_key}`]({link})" if link else f"`{book_key}`"

                    text = (
                        f"🎯 **{ev['net']:+.2f}% Taker Net EV** | [{sport_label}] {matchup}\n"
                        f"• **{m_key.upper()}:** {o['name']}{point_str} @ **{decimal_to_american(book_dec)}** ({book_display})\n"
                        f"• **Pinnacle Fair (Power):** {decimal_to_american(fair_dec)} ({fair_p * 100:.1f}%)\n"
                        f"• **Gross:** {ev['gross']:+.2f}% | **{ev['fee_label']}:** **{ev['net']:+.2f}%**\n"
                        f"• **½ Kelly Size ({pct:.2f}%):** **You:** ${stake:.2f} | **{WIFE_CODE_NAME}:** ${wife_stake:.2f}"
                    )
                    plays.append((ev["net"], text))
    return plays


def send_discord_message(content: str) -> None:
    chunk = ""
    for block in content.split("\n\n"):
        if len(chunk) + len(block) + 2 > 1900:
            requests.post(WEBHOOK_URL, json={"content": chunk,    "flags":  4}, timeout=15).raise_for_status()
            chunk = block
        else:
            chunk = f"{chunk}\n\n{block}" if chunk else block
    if chunk:
        requests.post(WEBHOOK_URL, json={"content": chunk, "flags": 4}, timeout=15).raise_for_status()


def main():
    sports, window_label = get_scheduled_sports()
    sport_labels = {
        "americanfootball_nfl": "NFL",
        "basketball_nba": "NBA",
        "icehockey_nhl": "NHL",
        "soccer_epl": "EPL",
    }

    all_plays = []
    remaining = "?"
    total_cost = 0
    total_games = 0

    for sport_key in sports:
        url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds/"
        params = {
            "apiKey": API_KEY,
            "bookmakers": BOOKMAKERS,
            "markets": MARKETS,
            "oddsFormat": "decimal",
            "includeLinks": "true",
        }
        resp = requests.get(url, params=params, timeout=20)
        resp.raise_for_status()
        games = resp.json()
        total_games += len(games)

        remaining = resp.headers.get("x-requests-remaining", remaining)
        last_cost = resp.headers.get("x-requests-last")
        if last_cost and last_cost.isdigit():
            total_cost += int(last_cost)

        label = sport_labels.get(sport_key, sport_key.upper())
        for game in games:
            all_plays.extend(find_ev_plays(game, label))

    # Combined best-first list across all sports (Taker Net EV%)
    all_plays.sort(key=lambda x: x[0], reverse=True)
    sorted_texts = [text for _, text in all_plays]

    if sorted_texts:
        header = (
            f"📊 **Pinnacle Power +EV (Taker-Only) — {window_label}**\n"
            f"_{len(sorted_texts)} play(s) ≥ +{MIN_NET_EV_PERCENT:.1f}% Taker Net EV across {len(sports)} sport(s), Best First_"
        )
        footer = f"_API Credits Remaining: {remaining} (This run: {total_cost})_"
        if datetime.now(ZoneInfo("America/New_York")).weekday() == 6:  # Sunday
            footer += "\n💡 *Sunday Bankroll Check: Check Juice Reel Total Wallet—if you're past ~$335, update `BANKROLL` in `scanner.py`!*"
        send_discord_message(header + "\n\n" + "\n\n".join(sorted_texts) + "\n\n" + footer)
    else:
        print(f"{window_label}: Scanned {total_games} games across {sports}. No plays met +{MIN_NET_EV_PERCENT:.1f}% Taker Net EV. Credits left: {remaining}")
        send_discord_message(
            f"No +EV plays found between {MIN_NET_EV_PERCENT}% and {MAX_NET_EV_PERCENT}% on this scan."
        )


if __name__ == "__main__":
    main()
