from collections import defaultdict

import requests

from investplan import db, kite_auth


def fetch_live_holdings(access_token: str, api_key: str):
    headers = {"Authorization": f"token {api_key}:{access_token}"}
    resp = requests.get("https://api.kite.trade/portfolio/holdings", headers=headers)
    resp.raise_for_status()
    holdings = resp.json()["data"]
    return {h["isin"]: {"symbol": h["tradingsymbol"], "quantity": h["quantity"]} for h in holdings}


def run():
    print("Logging into Kite to fetch LIVE current holdings (not cached data)...")
    user_id, access_token, profile = kite_auth.login_and_sync()
    api_key = kite_auth.os.environ["KITE_API_KEY"]
    current_holdings = fetch_live_holdings(access_token, api_key)
    print(f"Fetched {len(current_holdings)} live holdings for user_id={user_id}\n")

    conn = db.connect()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT isin, symbol, side, quantity FROM transactions WHERE user_id = %s",
            (user_id,),
        )
        rows = cur.fetchall()
    corporate_actions = db.get_corporate_actions_for_user(conn, user_id)
    conn.close()

    net_qty_by_isin = defaultdict(float)
    symbol_by_isin = {}
    for isin, symbol, side, quantity in rows:
        signed_qty = float(quantity) if side == "BUY" else -float(quantity)
        net_qty_by_isin[isin] += signed_qty
        symbol_by_isin[isin] = symbol

    # A demerger/split can introduce a brand-new ISIN (e.g. KWIL) that never
    # appears in `transactions` at all — keep its description as a last-resort
    # label, used only if neither live holdings nor transactions name it.
    label_by_isin = {}
    for action in corporate_actions:
        net_qty_by_isin[action["isin"]] += float(action["quantity_delta"])
        label_by_isin.setdefault(action["isin"], action["description"])

    print("=== RECONCILIATION: reconstructed net position vs. LIVE Kite holdings ===\n")
    all_isins = set(net_qty_by_isin) | set(current_holdings)
    for isin in sorted(all_isins):
        reconstructed = net_qty_by_isin.get(isin, 0)
        current = current_holdings.get(isin, {}).get("quantity")
        symbol = (
            current_holdings.get(isin, {}).get("symbol")
            or symbol_by_isin.get(isin)
            or label_by_isin.get(isin, "?")
        )

        if isin in current_holdings:
            match = "OK" if reconstructed == current else "MISMATCH"
            print(f"{symbol:15s} ({isin}): reconstructed={reconstructed:>8.1f}  kite_current={current:>8.1f}  [{match}]")
        else:
            print(f"{symbol:15s} ({isin}): reconstructed={reconstructed:>8.1f}  kite_current=(not held)  [historical, exited]")


if __name__ == "__main__":
    run()
