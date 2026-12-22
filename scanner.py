import os
import requests

API_KEY = os.environ["ODDS_API_KEY"]
WEBHOOK_URL = os.environ["DISCORD_WEBHOOK_URL"]

SPORT = "americanfootball_nfl"
MARKETS = "h2h,spreads,totals"
SHARP_BOOK = "pinnacle"
TARGET_BOOKS = {"draftkings", "prophetx", "kalshi", "polymarket"}
BOOKMAKERS = ",".join([SHARP_BOOK] + sorted(TARGET_BOOKS))

# Only alert on bets with at least +1.0% EV over Pinnacle's no-vig fair line
MIN_EV_PERCENT = 1.0


def decimal_to_american(dec: float) -> str:
    if dec >= 2.0:
        return f"+{int(round((dec - 1.0) * 100))}"
    return f"{int(round(-100.0 / (dec - 1.0)))}"


def devig_multiplicative(outcomes: list[dict]) -> dict:
    """Strips vig proportionally from Pinnacle outcomes -> {(name, point): fair_prob}."""
    implied = {}
    for o in outcomes:
        price = o.get("price")
        if not price or price <= 1.0:
            continue
        key = (o["name"], o.get("point"))
        implied[key] = 1.0 / price

    total = sum(implied.values())
    if total <= 0:
        return {}
    return {k: v / total for k, v in implied.items()}


def find_ev_plays(game: dict) -> list[str]:
    books = {b["key"]: b for b in game.get("bookmakers", [])}
    if SHARP_BOOK not in books:
        return []

    sharp_markets = {m["key"]: m for m in books[SHARP_BOOK].get("markets", [])}
    matchup = f"{game['away_team']} @ {game['home_team']}"
    plays = []

    for m_key in ("h2h", "spreads", "totals"):
        if m_key not in sharp_markets:
            continue

        fair_probs = devig_multiplicative(sharp_markets[m_key].get("outcomes", []))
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

                ev_pct = (fair_p * book_dec - 1.0) * 100.0
                if ev_pct >= MIN_EV_PERCENT:
                    fair_dec = 1.0 / fair_p
                    point = o.get("point")
                    point_str = f" {point:+g}" if isinstance(point, (int, float)) else ""
                    plays.append(
                        f"**+{ev_pct:.2f}% EV** | {matchup}\n"
                        f"• **{m_key.upper()}:** {o['name']}{point_str} @ **{decimal_to_american(book_dec)}** (`{book_key}`)\n"
                        f"• **Pinnacle Fair:** {decimal_to_american(fair_dec)} ({fair_p * 100:.1f}%)"
                    )
    return plays


def send_discord_message(content: str) -> None:
    # Discord limits a single message to 2000 characters
    chunk = ""
    for block in content.split("\n\n"):
        if len(chunk) + len(block) + 2 > 1900:
            requests.post(WEBHOOK_URL, json={"content": chunk}, timeout=15).raise_for_status()
            chunk = block
        else:
            chunk = f"{chunk}\n\n{block}" if chunk else block
    if chunk:
        requests.post(WEBHOOK_URL, json={"content": chunk}, timeout=15).raise_for_status()


def main():
    url = f"https://api.the-odds-api.com/v4/sports/{SPORT}/odds/"
    params = {
        "apiKey": API_KEY,
        "bookmakers": BOOKMAKERS,
        "markets": MARKETS,
        "oddsFormat": "decimal",
    }
    resp = requests.get(url, params=params, timeout=20)
    resp.raise_for_status()
    games = resp.json()

    all_plays = []
    for game in games:
        all_plays.extend(find_ev_plays(game))

    if all_plays:
        header = f"🎯 **Pinnacle +EV Scan ({len(all_plays)} edge(s) ≥ +{MIN_EV_PERCENT:.1f}%)**"
        send_discord_message(header + "\n\n" + "\n\n".join(all_plays))
    else:
        print(f"Scanned {len(games)} games. No plays met +{MIN_EV_PERCENT:.1f}% EV threshold.")


if __name__ == "__main__":
    main()
