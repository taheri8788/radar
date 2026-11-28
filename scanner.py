import json
import os
import time

import requests

VERSION = "v3"
CG = "https://api.coingecko.com/api/v3"
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
CG_KEY = os.environ.get("COINGECKO_KEY", "")
STATE_FILE = "state.json"
START = time.time()

CFG = {
    "MIN_MCAP": 2_000_000,
    "MAX_MCAP": 500_000_000,
    "MIN_VOL24": 500_000,
    "MAX_CH1H": 4,
    "MAX_CH24H": 15,
    "MAX_CH7D": 40,
    "MIN_EXCHANGES": 4,
    "MIN_EX_VOL": 5_000,
    "VOL_RATIO_30M": 2.0,
    "MIN_VOL30_USD": 20_000,
    "SPIKE_RATIO": 10,
    "SPIKE_CANDLES": 30,
    "MIN_SPIKE_USD": 3_000,
    "COOLDOWN_H": 3,
    "MAX_NEW_EX_CHECKS": 8,
    "MAX_1M_CHECKS": 40,
    "PAGES": 5,
    "TIME_BUDGET": 200,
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


def over_budget():
    return time.time() - START > CFG["TIME_BUDGET"]


def get(url, retries=3):
    headers = {"Accept": "application/json"}
    if CG_KEY:
        headers["x-cg-demo-api-key"] = CG_KEY
    for i in range(retries):
        if over_budget():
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
    if not isinstance(s, dict):
        s = {}
    s.setdefault("sent", {})
    s.setdefault("ex3", {})
    s.setdefault("last_check", {})
    s.pop("vol", None)
    return s


def save_state(state):
    now = time.time()
    state["sent"] = {k: v for k, v in state["sent"].items() if v > now - 3 * 86400}
    state["ex3"] = {k: v for k, v in state["ex3"].items() if v["t"] > now - 7 * 86400}
    state["last_check"] = {k: v for k, v in state["last_check"].items() if v > now - 86400}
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
    pairs = {}
    for t in data.get("tickers", []) or []:
        if t.get("is_stale") or t.get("is_anomaly"):
            continue
        ident = ((t.get("market") or {}).get("identifier") or "").lower()
        if ident not in KNOWN_CEX:
            continue
        vol = (t.get("converted_volume") or {}).get("usd") or 0
        if vol < CFG["MIN_EX_VOL"]:
            continue
        if ident not in names:
            names.append(ident)
        base, target = str(t.get("base") or ""), str(t.get("target") or "").upper()
        if base and target in ("USDT", "USDC"):
            if ident not in pairs or (target == "USDT" and pairs[ident][1] != "USDT"):
                pairs[ident] = [base, target]
    return {"names": names, "pairs": pairs}


def _j(url, params=None):
    r = requests.get(url, params=params, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
    if r.status_code != 200:
        return None
    return r.json()


def _binance_like(host, base, target):
    d = _j(f"{host}/api/v3/klines", {"symbol": f"{base}{target}".upper(), "interval": "1m", "limit": 70})
    if not isinstance(d, list) or len(d) < 5:
        return None
    return [float(k[7]) for k in d[:-1]]


def f_binance(base, target):
    return _binance_like("https://data-api.binance.vision", base, target)


def f_mexc(base, target):
    return _binance_like("https://api.mexc.com", base, target)


def f_okx(base, target):
    d = _j("https://www.okx.com/api/v5/market/candles",
           {"instId": f"{base}-{target}".upper(), "bar": "1m", "limit": "70"})
    rows = (d or {}).get("data") or []
    rows = [x for x in rows if str(x[8]) == "1"]
    if len(rows) < 5:
        return None
    rows.sort(key=lambda x: int(x[0]))
    return [float(x[7]) for x in rows]


def f_kucoin(base, target):
    d = _j("https://api.kucoin.com/api/v1/market/candles",
           {"type": "1min", "symbol": f"{base}-{target}".upper()})
    rows = (d or {}).get("data") or []
    if len(rows) < 6:
        return None
    rows.sort(key=lambda x: int(x[0]))
    return [float(x[6]) for x in rows[:-1]][-70:]


def f_gate(base, target):
    d = _j("https://api.gateio.ws/api/v4/spot/candlesticks",
           {"currency_pair": f"{base}_{target}".upper(), "interval": "1m", "limit": 70})
    if not isinstance(d, list):
        return None
    rows = [x for x in d if len(x) > 7 and str(x[7]).lower() == "true"]
    if len(rows) < 5:
        return None
    rows.sort(key=lambda x: int(x[0]))
    return [float(x[1]) for x in rows]


def f_bitget(base, target):
    d = _j("https://api.bitget.com/api/v2/spot/market/candles",
           {"symbol": f"{base}{target}".upper(), "granularity": "1min", "limit": "70"})
    rows = (d or {}).get("data") or []
    if len(rows) < 6:
        return None
    rows.sort(key=lambda x: int(x[0]))
    return [float(x[6]) for x in rows[:-1]]


FETCHERS = {"binance": f_binance, "okex": f_okx, "kucoin": f_kucoin,
            "gate": f_gate, "mxc": f_mexc, "bitget": f_bitget}


def get_1m_volumes(info):
    for ident in info["names"]:
        fn = FETCHERS.get(ident)
        pair = info["pairs"].get(ident)
        if not fn or not pair:
            continue
        try:
            vols = fn(pair[0], pair[1])
        except Exception as e:
            print("1m error", ident, e)
            vols = None
        if vols and len(vols) >= 60:
            return vols, ident
        time.sleep(0.3)
    return None, None


def find_spike(vols):
    vols = vols[-(CFG["SPIKE_CANDLES"] + 1):]
    best = None
    for i in range(1, len(vols)):
        prev, cur = vols[i - 1], vols[i]
        if prev > 0 and cur >= CFG["SPIKE_RATIO"] * prev and cur >= CFG["MIN_SPIKE_USD"]:
            ratio = cur / prev
            if best is None or ratio > best[0]:
                best = (ratio, cur, len(vols) - 1 - i)
    return best


def analyze_volume(vols):
    if len(vols) < 60:
        return None
    last30 = sum(vols[-30:])
    prev30 = sum(vols[-60:-30])
    if prev30 <= 0 or last30 < CFG["MIN_VOL30_USD"]:
        return None
    ratio = last30 / prev30
    if ratio < CFG["VOL_RATIO_30M"]:
        return None
    spike = find_spike(vols)
    if not spike:
        return None
    return {"last30": last30, "prev30": prev30, "ratio": ratio, "spike": spike}


def basic_filter(c):
    mcap = c.get("market_cap") or 0
    vol = c.get("total_volume") or 0
    if not (CFG["MIN_MCAP"] <= mcap <= CFG["MAX_MCAP"]) or vol < CFG["MIN_VOL24"]:
        return None
    label = f"{c.get('id','')} {c.get('name','')}".lower()
    if any(w in label for w in EXCLUDE_WORDS):
        return None
    price = c.get("current_price") or 0
    ch1 = c.get("price_change_percentage_1h_in_currency") or 0
    ch24 = c.get("price_change_percentage_24h_in_currency") or 0
    ch7 = c.get("price_change_percentage_7d_in_currency") or 0
    if 0.97 <= price <= 1.03 and abs(ch7) < 1:
        return None
    if abs(ch1) > CFG["MAX_CH1H"] or ch24 > CFG["MAX_CH24H"] or ch7 > CFG["MAX_CH7D"]:
        return None
    return {"ch1": ch1, "ch24": ch24, "ch7": ch7, "mcap": mcap, "vol24": vol, "turnover": vol / mcap}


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
    test = os.environ.get("TEST") == "1"
    now = time.time()
    state = load_state()
    coins = get_markets()
    print(f"scanned {len(coins)} coins")
    if not coins:
        if test:
            send("⚠️ لیست ارزها از CoinGecko گرفته نشد. چند دقیقه بعد دوباره تست کن.")
        save_state(state)
        return

    cands = []
    for c in coins:
        d = basic_filter(c)
        if not d:
            continue
        if now - state["sent"].get(c["id"], 0) < CFG["COOLDOWN_H"] * 3600:
            continue
        cands.append((c, d))
    cands.sort(key=lambda x: (state["last_check"].get(x[0]["id"], 0), -x[1]["turnover"]))

    st = {"scanned": len(coins), "basic": len(cands), "ex_ok": 0, "m1_ok": 0, "m1_fail": 0, "vol_pass": 0}
    best = None
    new_ex = 0
    m1 = 0
    for c, d in cands:
        if over_budget() or m1 >= CFG["MAX_1M_CHECKS"]:
            break
        info = state["ex3"].get(c["id"])
        if not info:
            if new_ex >= CFG["MAX_NEW_EX_CHECKS"]:
                continue
            new_ex += 1
            info = count_exchanges(c["id"])
            time.sleep(5)
            if info is None:
                continue
            info["t"] = now
            state["ex3"][c["id"]] = info
        if len(info["names"]) < CFG["MIN_EXCHANGES"]:
            continue
        st["ex_ok"] += 1
        m1 += 1
        vols, exch = get_1m_volumes(info)
        state["last_check"][c["id"]] = now
        if vols is None:
            st["m1_fail"] += 1
            continue
        st["m1_ok"] += 1
        res = analyze_volume(vols)
        if not res:
            continue
        st["vol_pass"] += 1
        if best is None or res["ratio"] > best["res"]["ratio"]:
            best = {"c": c, "d": d, "res": res, "info": info, "exch": exch}

    print(st)
    if test:
        send(f"✅ رادار وصل شد (نسخه {VERSION})\n"
             f"ارزهای بررسی‌شده: {st['scanned']}\n"
             f"بعد از فیلتر مارکت‌کپ/قیمت/حجم: {st['basic']}\n"
             f"با حداقل {CFG['MIN_EXCHANGES']} صرافی (تا اینجا): {st['ex_ok']}\n"
             f"داده ۱ دقیقه‌ای گرفته شد: {st['m1_ok']} | نشد: {st['m1_fail']}\n"
             f"پاس‌کننده‌ی شرط ۲ برابر شدن حجم ۳۰ دقیقه + اسپایک ۱۰ برابری: {st['vol_pass']}")

    if best:
        c, d, res, info = best["c"], best["d"], best["res"], best["info"]
        sp_ratio, sp_vol, sp_ago = res["spike"]
        msg = (
            f"🚨 تحرک مشکوک (بهترین ارز این دور): {c.get('symbol','').upper()} ({c.get('name')})\n"
            f"📊 حجم ۳۰ دقیقه اخیر: ${fmt(res['last30'])} | ۳۰ دقیقه قبل: ${fmt(res['prev30'])} → {res['ratio']:.1f} برابر\n"
            f"⚡ بزرگ‌ترین جهش ۱ دقیقه‌ای: {sp_ratio:.0f} برابر کندل قبلی (${fmt(sp_vol)}) حدود {sp_ago + 1} دقیقه پیش\n"
            f"رتبه مارکت‌کپ: {c.get('market_cap_rank')} | مارکت‌کپ: ${fmt(d['mcap'])}\n"
            f"تغییر قیمت: ۱ساعت {d['ch1']:+.1f}٪ | ۲۴ساعت {d['ch24']:+.1f}٪ | ۷روز {d['ch7']:+.1f}٪\n"
            f"صرافی‌ها ({len(info['names'])}): {', '.join(info['names'][:6])}\n"
            f"منبع کندل ۱ دقیقه‌ای: {best['exch']}\n"
            f"https://www.coingecko.com/en/coins/{c['id']}\n"
            f"⚠️ قبل از هر خرید خودت بررسی کن. (نسخه {VERSION})"
        )
        send(msg)
        state["sent"][c["id"]] = now
    elif st["m1_fail"] >= 3 and st["m1_ok"] == 0 and now - state.get("warn_t", 0) > 86400:
        send("⚠️ چند ارز شرط‌های اولیه رو پاس کردن ولی داده‌ی کندل ۱ دقیقه‌ای از صرافی‌ها گرفته نشد. اگه چند روز تکرار شد به من خبر بده.")
        state["warn_t"] = now

    save_state(state)
    print("alert sent" if best else "no alert")


if __name__ == "__main__":
    main()
