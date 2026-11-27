import json
import os
import time

import requests

CG = "https://api.coingecko.com/api/v3"
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
CG_KEY = os.environ.get("COINGECKO_KEY", "")
STATE_FILE = "state.json"
START = time.time()

CFG = {
    "MIN_MCAP": 2_000_000,
    "MAX_MCAP": 500_000_000,
    "MIN_VOL24": 300_000,
    "MIN_TURNOVER": 0.15,
    "MAX_TURNOVER": 3.0,
    "MAX_CH1H": 6,
    "MAX_CH24H": 20,
    "MAX_CH7D": 40,
    "MIN_EXCHANGES": 4,
    "MIN_EX_VOL": 5_000,
    "MIN_SCORE": 55,
    "COOLDOWN_H": 24,
    "MAX_ALERTS": 5,
    "PAGES": 5,
    "TIME_BUDGET": 240,
}

KNOWN_CEX = {
    "binance", "gdax", "kraken", "okex", "bybit_spot", "kucoin", "gate", "mxc", "bitget",
    "huobi", "crypto_com", "bitfinex", "bitstamp", "upbit", "bithumb", "bingx", "lbank",
    "whitebit", "bitmart", "coinex", "ascendex", "bitrue", "phemex", "poloniex", "hitbtc",
    "digifinex", "toobit", "gemini", "bitflyer", "coinone", "korbit", "indodax", "btse",
    "bitvavo", "bitkub", "bkex", "xt", "azbit", "tapbit", "weex", "ourbit", "bitunix",
    "btcc", "bitdelta", "bitopro", "probit", "bitmex", "deepcoin", "pionex", "blofin",
}

EXCLUDE_WORDS = ("tokenized", "robinhood", "wrapped", "bridged", "staked", "stock",
                 "etf", "synthetic", "xstock")


def get(url, retries=3):
    headers = {"Accept": "application/json"}
    if CG_KEY:
        headers["x-cg-demo-api-key"] = CG_KEY
    for i in range(retries):
        if time.time() - START > CFG["TIME_BUDGET"]:
            return None
        try:
            r = requests.get(url, timeout=20, headers=headers)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 429:
                time.sleep(20 * (i + 1))
            else:
                time.sleep(2)
        except Exception:
            time.sleep(2)
    return None


def send(text):
    if not TOKEN or not CHAT:
        print("Telegram not configured:\n", text)
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={"chat_id": CHAT, "text": text, "disable_web_page_preview": "true"},
            timeout=15,
        )
    except Exception as e:
        print("send failed", e)


def load_state():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
    except Exception:
        s = {}
    if not isinstance(s, dict) or "sent" not in s:
        s = {}
    s.setdefault("sent", {})
    s.setdefault("vol", {})
    s.setdefault("ex2", {})
    return s


def save_state(state):
    now = time.time()
    state["sent"] = {k: v for k, v in state["sent"].items() if v > now - 3 * 86400}
    state["ex2"] = {k: v for k, v in state["ex2"].items() if v["t"] > now - 7 * 86400}
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def get_markets():
    coins = []
    for page in range(1, CFG["PAGES"] + 1):
        data = get(
            f"{CG}/coins/markets?vs_currency=usd&order=market_cap_desc&per_page=250"
            f"&page={page}&price_change_percentage=1h,24h,7d"
        )
        if not data:
            break
        coins.extend(data)
        time.sleep(4)
    return coins


def count_exchanges(coin_id):
    data = get(f"{CG}/coins/{coin_id}/tickers?order=volume_desc&depth=false&include_exchange_logo=false")
    if data is None:
        return None
    names = []
    for t in data.get("tickers", []) or []:
        if t.get("is_stale") or t.get("is_anomaly"):
            continue
        ident = ((t.get("market") or {}).get("identifier") or "").lower()
        if ident not in KNOWN_CEX:
            continue
        vol = (t.get("converted_volume") or {}).get("usd") or 0
        if vol >= CFG["MIN_EX_VOL"] and ident not in names:
            names.append(ident)
    return names


def score_coin(c, state, now):
    mcap = c.get("market_cap") or 0
    vol = c.get("total_volume") or 0
    if not (CFG["MIN_MCAP"] <= mcap <= CFG["MAX_MCAP"]) or vol < CFG["MIN_VOL24"]:
        return None
    label = f"{c.get('id','')} {c.get('name','')}".lower()
    if any(w in label for w in EXCLUDE_WORDS):
        return None
    price = c.get("current_price") or 0
    if 0.97 <= price <= 1.03 and abs(c.get("price_change_percentage_7d_in_currency") or 0) < 1:
        return None
    ch1 = c.get("price_change_percentage_1h_in_currency") or 0
    ch24 = c.get("price_change_percentage_24h_in_currency") or 0
    ch7 = c.get("price_change_percentage_7d_in_currency") or 0
    if abs(ch1) > CFG["MAX_CH1H"] or ch24 > CFG["MAX_CH24H"] or ch7 > CFG["MAX_CH7D"]:
        return None
    turnover = vol / mcap
    if turnover < CFG["MIN_TURNOVER"] or turnover > CFG["MAX_TURNOVER"]:
        return None

    score = 50 if turnover >= 0.5 else 40 if turnover >= 0.3 else 30
    score += 20 if (abs(ch1) <= 2 and abs(ch24) <= 8) else 10

    growth = None
    snap = state["vol"].get(c["id"])
    if snap and now - snap["t"] >= 3600 and snap["v"] > 0:
        growth = vol / snap["v"]
        score += 30 if growth >= 1.3 else 20 if growth >= 1.15 else 10 if growth >= 1.07 else 0

    return score, {"turnover": turnover, "growth": growth, "ch1": ch1, "ch24": ch24,
                   "ch7": ch7, "mcap": mcap, "vol": vol}


def update_snapshots(state, coins, now):
    keep = {}
    for c in coins:
        mcap = c.get("market_cap") or 0
        vol = c.get("total_volume") or 0
        if not (CFG["MIN_MCAP"] <= mcap <= CFG["MAX_MCAP"]) or vol < CFG["MIN_VOL24"]:
            continue
        snap = state["vol"].get(c["id"])
        if snap and now - snap["t"] < 3 * 3600:
            keep[c["id"]] = snap
        else:
            keep[c["id"]] = {"t": now, "v": vol}
    state["vol"] = keep


def fmt(n):
    n = float(n or 0)
    if n >= 1e9:
        return f"{n/1e9:.2f}B"
    if n >= 1e6:
        return f"{n/1e6:.2f}M"
    if n >= 1e3:
        return f"{n/1e3:.1f}K"
    return f"{n:.0f}"


def main():
    if os.environ.get("TEST") == "1":
        send("✅ رادار وصل شد و کار می‌کنه.")

    now = time.time()
    state = load_state()
    coins = get_markets()
    print(f"scanned {len(coins)} coins")
    if not coins:
        save_state(state)
        return

    cands = []
    for c in coins:
        res = score_coin(c, state, now)
        if not res or res[0] < CFG["MIN_SCORE"]:
            continue
        if now - state["sent"].get(c["id"], 0) < CFG["COOLDOWN_H"] * 3600:
            continue
        cands.append((res[0], c, res[1]))
    cands.sort(key=lambda x: -x[0])
    print(f"candidates before exchange check: {len(cands)}")

    alerts = 0
    checked = 0
    for score, c, d in cands:
        if alerts >= CFG["MAX_ALERTS"] or time.time() - START > CFG["TIME_BUDGET"]:
            break
        cached = state["ex2"].get(c["id"])
        if cached:
            names = cached["names"]
        else:
            if checked >= 8:
                continue
            checked += 1
            names = count_exchanges(c["id"])
            time.sleep(5)
            if names is None:
                continue
            state["ex2"][c["id"]] = {"t": now, "names": names}
        if len(names) < CFG["MIN_EXCHANGES"]:
            continue

        g = f"{d['growth']:.2f}x" if d["growth"] else "نامشخص"
        msg = (
            f"🚨 تحرک مشکوک: {c.get('symbol','').upper()} ({c.get('name')})\n"
            f"امتیاز: {score}/100 | رتبه مارکت‌کپ: {c.get('market_cap_rank')}\n"
            f"حجم ۲۴ساعته: ${fmt(d['vol'])} ({d['turnover']*100:.0f}٪ مارکت‌کپ)\n"
            f"رشد حجم نسبت به چند ساعت پیش: {g}\n"
            f"تغییر قیمت: ۱ساعت {d['ch1']:+.1f}٪ | ۲۴ساعت {d['ch24']:+.1f}٪ | ۷روز {d['ch7']:+.1f}٪\n"
            f"مارکت‌کپ: ${fmt(d['mcap'])}\n"
            f"صرافی‌ها ({len(names)}): {', '.join(names[:6])}\n"
            f"https://www.coingecko.com/en/coins/{c['id']}\n"
            f"⚠️ قبل از هر خرید خودت بررسی کن."
        )
        send(msg)
        state["sent"][c["id"]] = now
        alerts += 1
        time.sleep(1)

    update_snapshots(state, coins, now)
    save_state(state)
    print(f"alerts sent: {alerts}")


if __name__ == "__main__":
    main()
