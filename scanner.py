import os
import requests

API_KEY = os.environ["ODDS_API_KEY"]
WEBHOOK_URL = os.environ["DISCORD_WEBHOOK_URL"]

# Keep 5 active sports at 1 run/day = 15 credits/run (~450 credits/mo, under the 500 free cap).
# Uncomment soccer_epl on weekends or if you upgrade your API tier.
SPORTS = [
    "americanfootball_nfl",
    "americanfootball_ncaaf",
    "icehockey_nhl",
    "basketball_nba",
    "basketball_ncaab",
    # "soccer_epl",
]

MARKETS = "h2h,spreads,totals"
TARGET_BOOKS = {"draftkings", "prophetx", "kalshi", "polymarket"}

def fmt_odds(odds):
    return f"+{odds}" if odds > 0 else str(odds)

def fmt_pt(pt):
    return f"+{pt:g}" if pt > 0 else f"{pt:g}"

def main():
    lines = []
    remaining = "N/A"

    for sport in SPORTS:
        url = f"https://api.the-odds-api.com/v4/sports/{sport}/odds/"
        params = {
            "apiKey": API_KEY,
            "bookmakers": "draftkings,prophetx,kalshi,polymarket",
            "markets": MARKETS,
            "oddsFormat": "american",
        }
        resp = requests.get(url, params=params, timeout=15)
        if resp.status_code == 404:
            continue
        resp.raise_for_status()

        remaining = resp.headers.get("x-requests-remaining", "N/A")
        events = resp.json()
        if not events:
            continue

        sport_lines = []
        for ev in events:
            away, home = ev["away_team"], ev["home_team"]
            best_ml = {away: None, home: None}
            if sport.startswith("soccer_"):
                best_ml["Draw"] = None
            best_spread = {away: None, home: None}      # (point, price, book)
            best_total = {"Over": None, "Under": None}  # (point, price, book)

            for bk in ev.get("bookmakers", []):
                if bk["key"] not in TARGET_BOOKS:
                    continue
                title = bk["title"]
                for mkt in bk.get("markets", []):
                    key = mkt["key"]
                    for out in mkt["outcomes"]:
                        name, price = out["name"], out["price"]
                        point = out.get("point")

                        if key == "h2h" and name in best_ml:
                            if best_ml[name] is None or price > best_ml[name][0]:
                                best_ml[name] = (price, title)

                        elif key == "spreads" and name in best_spread and point is not None:
                            cur = best_spread[name]
                            if cur is None or point > cur[0] or (point == cur[0] and price > cur[1]):
                                best_spread[name] = (point, price, title)

                        elif key == "totals" and name in best_total and point is not None:
                            cur = best_total[name]
                            if cur is None:
                                best_total[name] = (point, price, title)
                            elif name == "Over" and (point < cur[0] or (point == cur[0] and price > cur[1])):
                                best_total[name] = (point, price, title)
                            elif name == "Under" and (point > cur[0] or (point == cur[0] and price > cur[1])):
                                best_total[name] = (point, price, title)

            game_parts = []
            if best_ml[away] and best_ml[home]:
                ml_str = f"ML: {away} `{fmt_odds(best_ml[away][0])}` ({best_ml[away][1]}) | {home} `{fmt_odds(best_ml[home][0])}` ({best_ml[home][1]})"
                if "Draw" in best_ml and best_ml["Draw"]:
                    ml_str += f" | Draw `{fmt_odds(best_ml['Draw'][0])}` ({best_ml['Draw'][1]})"
                game_parts.append(ml_str)

            if best_spread[away] and best_spread[home]:
                a_pt, a_pr, a_bk = best_spread[away]
                h_pt, h_pr, h_bk = best_spread[home]
                game_parts.append(
                    f"Spread: {away} `{fmt_pt(a_pt)} ({fmt_odds(a_pr)})` ({a_bk}) | {home} `{fmt_pt(h_pt)} ({fmt_odds(h_pr)})` ({h_bk})"
                )

            if best_total["Over"] and best_total["Under"]:
                o_pt, o_pr, o_bk = best_total["Over"]
                u_pt, u_pr, u_bk = best_total["Under"]
                game_parts.append(
                    f"Total: O `{o_pt:g} ({fmt_odds(o_pr)})` ({o_bk}) | U `{u_pt:g} ({fmt_odds(u_pr)})` ({u_bk})"
                )

            if game_parts:
                sport_lines.append(f"• **{away} @ {home}**\n  " + "\n  ".join(game_parts))

        if sport_lines:
            lines.append(f"\n**{sport.replace('_', ' ').upper()}**")
            lines.extend(sport_lines[:6])

    if not lines:
        return

    lines.append(f"\n*Credits left this month: {remaining}*")
    message = "\n".join(lines).strip()

    for i in range(0, len(message), 1900):
        requests.post(WEBHOOK_URL, json={"content": message[i : i + 1900]}, timeout=15).raise_for_status()

if __name__ == "__main__":
    main()
