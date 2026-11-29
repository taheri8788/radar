# -*- coding: utf-8 -*-
import os, re, time, calendar, threading, traceback, html
import html as htmllib
from datetime import datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor

import requests
import numpy as np
import pandas as pd
import feedparser
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

# ===================== تنظیمات =====================
TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TZ = ZoneInfo(os.environ.get("BOT_TZ", "Asia/Tehran"))
REPORT_HOUR = int(os.environ.get("REPORT_HOUR", "9"))
MAX_RUNTIME_MIN = int(os.environ.get("MAX_RUNTIME_MIN", "0"))

# قانون ۱: کوین‌های ریزشی
SCAN_INTERVAL_MIN = 10          # هر چند دقیقه یک بار اسکن شود
MAX_ALERTS_PER_COIN_PER_DAY = 3  # حداکثر هشدار هر کوین در روز
MIN_DROP_FROM_ATH = 95.0
MIN_EXCHANGES = 4
WINDOW_MIN = 20
VOL_MULT = 15.0
MIN_BUY_USD = 12000.0
MIN_PREV_VOL_USD = 150.0
MIN_24H_VOL_USD = 100000.0
MIN_BUY_RATIO = 0.55
MAX_CANDLE_PUMP_PCT = 40.0

# قانون ۲: بیت‌کوین
BTC_RANGE_USD = 600.0
BTC_POLL_SEC = 15

# قانون ۳: الگوی دو کندلی کف/سقف
PATTERN_CHECK_SEC = 300
PATTERN_TFS = [("1h", "۱ ساعته"), ("4h", "۴ ساعته"), ("1d", "روزانه")]

# ===================== ابزارها =====================
UA = {"User-Agent": "Mozilla/5.0 (compatible; RadarBot/2.0)"}
lock = threading.Lock()
state = {"chat_id": CHAT_ID, "started": time.time(), "alerts": 0, "verified": 0, "scanned": 0}
src_down = {}
day_counts = {}
seen_candles = set()
btc_alerted = set()
pattern_seen = set()
report_flag = threading.Event()
last_report_date = {"d": None}


def log(*a):
    print(datetime.now(TZ).strftime("%H:%M:%S"), *a, flush=True)


def http_json(url, params=None, timeout=15):
    try:
        r = requests.get(url, params=params, headers=UA, timeout=timeout)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, None
    except Exception:
        return 0, None


# ===================== تلگرام =====================
def tg(method, **kw):
    if not TOKEN:
        return None
    try:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", timeout=40, **kw)
        return r.json()
    except Exception as e:
        log("telegram error", e)
        return None


def _raw_send(text):
    cid = state["chat_id"]
    if not cid:
        log("chat id نامشخص است؛ در تلگرام به ربات /start بفرستید")
        return
    while text:
        chunk, text = text[:3900], text[3900:]
        tg("sendMessage", data={"chat_id": cid, "text": chunk, "disable_web_page_preview": "true"})


def send_photo(path, caption=""):
    cid = state["chat_id"]
    if not cid:
        return
    with open(path, "rb") as f:
        tg("sendPhoto", data={"chat_id": cid, "caption": caption[:1000]}, files={"photo": f})


# ===================== دریافت کندل از چند صرافی =====================
INTERVAL_MS = {"1m": 60_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}


def _f(x):
    return float(x)


def _mark(rows, interval):
    now = int(time.time() * 1000)
    for r in rows:
        r.append(r[0] + INTERVAL_MS[interval] <= now)
    return rows


def k_binance(base, interval, limit):
    for host in ("https://data-api.binance.vision", "https://api.binance.com"):
        st, d = http_json(host + "/api/v3/klines", {"symbol": base + "USDT", "interval": interval, "limit": limit})
        if st in (451, 403, 418, 429):
            src_down["binance"] = time.time() + 900
            continue
        if st == 200 and isinstance(d, list) and d:
            return _mark([[int(x[0]), _f(x[1]), _f(x[2]), _f(x[3]), _f(x[4]), _f(x[7]), _f(x[10])] for x in d], interval)
        if st == 400:
            return None
    return None


def k_okx(base, interval, limit):
    bar = {"1m": "1m", "1h": "1H", "4h": "4H", "1d": "1D"}[interval]
    st, d = http_json("https://www.okx.com/api/v5/market/candles", {"instId": base + "-USDT", "bar": bar, "limit": min(limit, 300)})
    if st in (403, 429):
        src_down["okx"] = time.time() + 600
        return None
    if st == 200 and d and d.get("code") == "0" and d.get("data"):
        rows = [[int(x[0]), _f(x[1]), _f(x[2]), _f(x[3]), _f(x[4]), _f(x[7]), None] for x in d["data"]]
        rows.sort(key=lambda r: r[0])
        return _mark(rows, interval)
    return None


def k_kucoin(base, interval, limit):
    typ = {"1m": "1min", "1h": "1hour", "4h": "4hour", "1d": "1day"}[interval]
    start = int(time.time() - limit * INTERVAL_MS[interval] / 1000)
    st, d = http_json("https://api.kucoin.com/api/v1/market/candles", {"symbol": base + "-USDT", "type": typ, "startAt": start})
    if st in (403, 429):
        src_down["kucoin"] = time.time() + 600
        return None
    if st == 200 and d and d.get("data"):
        rows = [[int(x[0]) * 1000, _f(x[1]), _f(x[3]), _f(x[4]), _f(x[2]), _f(x[6]), None] for x in d["data"]]
        rows.sort(key=lambda r: r[0])
        return _mark(rows[-limit:], interval)
    return None


def k_mexc(base, interval, limit):
    itv = {"1m": "1m", "1h": "60m", "4h": "4h", "1d": "1d"}[interval]
    st, d = http_json("https://api.mexc.com/api/v3/klines", {"symbol": base + "USDT", "interval": itv, "limit": limit})
    if st in (403, 429):
        src_down["mexc"] = time.time() + 600
        return None
    if st == 200 and isinstance(d, list) and d:
        return _mark([[int(x[0]), _f(x[1]), _f(x[2]), _f(x[3]), _f(x[4]), _f(x[7]), None] for x in d], interval)
    return None


SOURCES = {"binance": k_binance, "okx": k_okx, "kucoin": k_kucoin, "mexc": k_mexc}
MAJOR_ORDER = ["okx", "kucoin", "binance", "mexc"]
ALT_ORDER = ["binance", "mexc", "okx", "kucoin"]
coin_src = {}
coin_nosrc = {}


def get_klines(base, interval, limit, order=None):
    now = time.time()
    if base in coin_nosrc and coin_nosrc[base] > now:
        return None, None
    order = list(order or ALT_ORDER)
    if base in coin_src and coin_src[base] in order:
        order.remove(coin_src[base])
        order.insert(0, coin_src[base])
    for name in order:
        if src_down.get(name, 0) > now:
            continue
        try:
            rows = SOURCES[name](base, interval, limit)
        except Exception:
            rows = None
        if rows:
            coin_src[base] = name
            return rows, name
    coin_nosrc[base] = now + (300 if base in ("BTC", "ETH") else 6 * 3600)
    return None, None


# ===================== قانون ۱: کوین‌های ریزشی =====================
STABLES = {"usdt", "usdc", "dai", "busd", "tusd", "fdusd", "usde", "usdd", "pyusd", "usdp", "gusd", "eurc"}
candidates = {}
verified = {}


def refresh_candidates():
    found = {}
    for page in range(1, 7):
        for attempt in range(3):
            st, d = http_json("https://api.coingecko.com/api/v3/coins/markets", {
                "vs_currency": "usd", "order": "volume_desc", "per_page": 250, "page": page})
            if st == 429:
                time.sleep(40)
                continue
            break
        if st != 200 or not isinstance(d, list):
            continue
        for c in d:
            try:
                ath = c.get("ath_change_percentage")
                vol = c.get("total_volume") or 0
                sym = (c.get("symbol") or "").lower()
                if ath is None or sym in STABLES:
                    continue
                if ath <= -MIN_DROP_FROM_ATH and vol >= MIN_24H_VOL_USD:
                    found[c["id"]] = {"id": c["id"], "base": sym.upper(), "name": c.get("name"),
                                      "ath": ath, "vol24": vol, "mcap": c.get("market_cap") or 0,
                                      "price": c.get("current_price")}
            except Exception:
                continue
        time.sleep(4)
    if found:
        candidates.clear()
        candidates.update(found)
    log(f"کاندیدها: {len(candidates)}")


def count_exchanges(cid):
    st, d = http_json(f"https://api.coingecko.com/api/v3/coins/{cid}/tickers",
                      {"include_exchange_logo": "false", "depth": "false", "page": 1})
    if st == 429:
        time.sleep(40)
        return None
    if st != 200 or not d:
        return None
    ex = set()
    for t in d.get("tickers", []):
        if t.get("is_anomaly") or t.get("is_stale"):
            continue
        m = (t.get("market") or {}).get("identifier")
        if m:
            ex.add(m)
    return len(ex)


def verifier_loop():
    last_refresh = 0
    while True:
        try:
            if time.time() - last_refresh > 3 * 3600:
                refresh_candidates()
                last_refresh = time.time()
            todo = [c for c in candidates.values()
                    if c["id"] not in verified or time.time() - verified[c["id"]]["ts"] > 24 * 3600]
            todo.sort(key=lambda c: -c["vol24"])
            if not todo:
                time.sleep(60)
                continue
            for c in todo:
                n = count_exchanges(c["id"])
                if n is not None:
                    verified[c["id"]] = {"base": c["base"], "n_ex": n, "ts": time.time()}
                    state["verified"] = sum(1 for v in verified.values() if v["n_ex"] >= MIN_EXCHANGES)
                time.sleep(2.6)
                if time.time() - last_refresh > 3 * 3600:
                    break
        except Exception:
            traceback.print_exc()
            time.sleep(30)


def fmt_usd(x):
    return f"${x:,.0f}"


def safe(fn, *a):
    try:
        return fn(*a)
    except Exception:
        return None


def scanner_loop():
    pool = ThreadPoolExecutor(max_workers=8)
    while True:
        t0 = time.time()
        try:
            coins = [candidates[i] for i, v in verified.items() if v["n_ex"] >= MIN_EXCHANGES and i in candidates]
            results = list(pool.map(lambda c: (c, safe(check_coin, c)), coins))
            state["scanned"] = len(coins)
            for c, r in results:
                if not r:
                    continue
                key = c["id"]
                seen_candles.add((c["base"], r["ts"]))
                today = datetime.now(TZ).date()
                with lock:
                    n = day_counts.get((key, today), 0)
                    if n >= MAX_ALERTS_PER_COIN_PER_DAY:
                        continue
                    day_counts[(key, today)] = n + 1
                state["alerts"] += 1
                n_ex = verified[key]["n_ex"]
                t = datetime.fromtimestamp(r["ts"] / 1000, TZ).strftime("%H:%M")
                send(
                    f"🚨 هشدار حجم غیرعادی ({n + 1} از {MAX_ALERTS_PER_COIN_PER_DAY} امروز)\n"
                    f"💎 {c['name']} ({c['base']})\n"
                    f"📉 ریزش از سقف تاریخی: {abs(c['ath']):.1f}%\n"
                    f"🏦 لیست‌شده در {n_ex} صرافی\n"
                    f"⏱ کندل ۱ دقیقه‌ای ساعت {t}\n"
                    f"📊 حجم کندل: {fmt_usd(r['vol'])} (کندل قبل: {fmt_usd(r['prev'])})\n"
                    f"🔥 {r['mult']:.0f} برابر کندل قبلی\n"
                    f"🟢 خرید در کندل: {fmt_usd(r['buy'])}{'' if r['exact'] else ' (تخمینی)'}\n"
                    f"📈 رشد کندل: {r['pump']:.1f}% | قیمت: {r['price']:.8g}$\n"
                    f"💰 حجم ۲۴س: {fmt_usd(c['vol24'])} | ارزش بازار: {fmt_usd(c['mcap'])}\n"
                    f"🔗 https://www.coingecko.com/en/coins/{c['id']}\n"
                    f"⚠️ سیگنال به‌معنی تضمین پامپ نیست؛ خودتان بررسی کنید."
                )
            if len(seen_candles) > 20000:
                seen_candles.clear()
        except Exception:
            traceback.print_exc()
        interval = SCAN_INTERVAL_MIN * 60
        if time.time() - state["started"] < 1500:
            interval = min(interval, 120)   # در ۲۵ دقیقه اول چون هنوز کوین‌ها در حال تأیید شدن‌اند، سریع‌تر
        time.sleep(max(5, interval - (time.time() - t0)))


# ===================== قانون ۲: بیت‌کوین =====================
def btc_loop():
    while True:
        try:
            rows, src = get_klines("BTC", "1m", 5, MAJOR_ORDER)
            if rows:
                for r in rows[-2:]:
                    ts, o, h, l, c = r[0], r[1], r[2], r[3], r[4]
                    rng = h - l
                    if rng >= BTC_RANGE_USD and ts not in btc_alerted:
                        btc_alerted.add(ts)
                        if len(btc_alerted) > 500:
                            btc_alerted.clear()
                        t = datetime.fromtimestamp(ts / 1000, TZ).strftime("%H:%M")
                        dirn = "صعودی 📈" if c >= o else "نزولی 📉"
                        send(
                            "🟡🟡🟡🟡🟡🟡🟡🟡🟡🟡\n"
                            "🟨 هشدار نوسان شدید بیت‌کوین 🟨\n"
                            "🟡🟡🟡🟡🟡🟡🟡🟡🟡🟡\n"
                            f"⏱ کندل ۱ دقیقه‌ای ساعت {t}\n"
                            f"↕️ فاصله سقف تا کف: {rng:,.0f}$\n"
                            f"⬆️ سقف: {h:,.0f}$\n"
                            f"⬇️ کف: {l:,.0f}$\n"
                            f"🔹 حرکت کندل: {dirn}\n"
                            f"💵 قیمت فعلی: {c:,.0f}$"
                        )
        except Exception:
            traceback.print_exc()
        time.sleep(BTC_POLL_SEC)


# ===================== اندیکاتورها و الگوها =====================
def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(s, n=14):
    d = s.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def atr(df, n=14):
    pc = df.c.shift(1)
    tr = pd.concat([df.h - df.l, (df.h - pc).abs(), (df.l - pc).abs()], axis=1).max(axis=1)
    return tr.rolling(n).mean()


def tweezer(df):
    """دوقلوی کف: دو کندل با کف تقریباً برابر بعد از ریزش. دوقلوی سقف: دو کندل با سقف تقریباً برابر بعد از صعود."""
    if len(df) < 20:
        return None
    a, b = df.iloc[-2], df.iloc[-1]
    at = atr(df).iloc[-1]
    if at is None or np.isnan(at) or at <= 0:
        return None
    tol = 0.15 * at
    prior = df.iloc[-12:-2]
    if (abs(a.l - b.l) <= tol and min(a.l, b.l) <= prior.l.min() and a.c < a.o and b.c > b.o
            and df.c.iloc[-3] < df.c.iloc[-8]):
        return "bottom"
    if (abs(a.h - b.h) <= tol and max(a.h, b.h) >= prior.h.max() and a.c > a.o and b.c < b.o
            and df.c.iloc[-3] > df.c.iloc[-8]):
        return "top"
    return None


def candle_pattern(df):
    a, b = df.iloc[-2], df.iloc[-1]
    body = abs(b.c - b.o)
    rng = b.h - b.l
    lower = min(b.o, b.c) - b.l
    upper = b.h - max(b.o, b.c)
    tw = tweezer(df)
    if tw == "bottom":
        return 1, "دوقلوی کف (Tweezer Bottom) 🟢🟢"
    if tw == "top":
        return -1, "دوقلوی سقف (Tweezer Top) 🔴🔴"
    if rng > 0 and body <= 0.1 * rng:
        return 0, "دوجی (تردید بازار) ➖"
    if a.c < a.o and b.c > b.o and b.o <= a.c and b.c >= a.o:
        return 1, "پوشای صعودی 🟢"
    if a.c > a.o and b.c < b.o and b.o >= a.c and b.c <= a.o:
        return -1, "پوشای نزولی 🔴"
    if body > 0 and lower >= 2 * body and upper <= 0.5 * body:
        return 1, "چکش (برگشت صعودی احتمالی) 🔨"
    if body > 0 and upper >= 2 * body and lower <= 0.5 * body:
        return -1, "ستاره دنباله‌دار (برگشت نزولی احتمالی) 🌠"
    return 0, "الگوی خاصی نیست"


def pattern_loop():
    time.sleep(30)
    while True:
        try:
            for base in ("BTC", "ETH"):
                for tf, fa in PATTERN_TFS:
                    rows, _ = get_klines(base, tf, 80, MAJOR_ORDER)
                    if not rows:
                        continue
                    closed = [r for r in rows if r[7]]
                    if len(closed) < 20:
                        continue
                    df = pd.DataFrame([r[:6] for r in closed], columns=["t", "o", "h", "l", "c", "v"])
                    kind = tweezer(df)
                    if not kind:
                        continue
                    ts = int(df.t.iloc[-1])
                    key = (base, tf, ts)
                    if key in pattern_seen:
                        continue
                    pattern_seen.add(key)
                    if time.time() * 1000 - (ts + INTERVAL_MS[tf]) > 20 * 60 * 1000:
                        continue   # قدیمی است
                    a, b = df.iloc[-2], df.iloc[-1]
                    price = rows[-1][4]
                    if kind == "bottom":
                        head = f"🟢🟢 دوقلوی کف (Tweezer Bottom) — {base} تایم‌فریم {fa}"
                        lvl = f"⬇️ کف مشترک: {min(a.l, b.l):,.2f}$ (کف‌ها: {a.l:,.2f} و {b.l:,.2f})"
                        note = "📌 احتمال برگشت صعودی؛ بهتر است با کندل بعدی تأیید شود. حد ضرر منطقی: زیر کف مشترک."
                        candles = "🟥🟩"
                    else:
                        head = f"🔴🔴 دوقلوی سقف (Tweezer Top) — {base} تایم‌فریم {fa}"
                        lvl = f"⬆️ سقف مشترک: {max(a.h, b.h):,.2f}$ (سقف‌ها: {a.h:,.2f} و {b.h:,.2f})"
                        note = "📌 احتمال برگشت نزولی؛ بهتر است با کندل بعدی تأیید شود. حد ضرر منطقی: بالای سقف مشترک."
                        candles = "🟩🟥"
                    send(f"🕯 {head}\n{candles} دو کندل آخر\n{lvl}\n💵 قیمت فعلی: {price:,.2f}$\n{note}\n⚠️ الگو تضمین نیست.")
        except Exception:
            traceback.print_exc()
        time.sleep(PATTERN_CHECK_SEC)


def technical_votes(df):
    c, h, l, v = df.c, df.h, df.l, df.v
    votes = []
    r = rsi(c).iloc[-1]
    votes.append(("RSI", 1 if r < 30 else -1 if r > 70 else 0, f"{r:.0f}"))
    macd = ema(c, 12) - ema(c, 26)
    sig = ema(macd, 9)
    hist = macd - sig
    votes.append(("MACD", 1 if macd.iloc[-1] > sig.iloc[-1] else -1, ""))
    votes.append(("MACD hist", 1 if hist.iloc[-1] > hist.iloc[-2] else -1, ""))
    e20, e50, e200 = ema(c, 20), ema(c, 50), ema(c, 200)
    votes.append(("EMA20/50", 1 if e20.iloc[-1] > e50.iloc[-1] else -1, ""))
    votes.append(("EMA50/200", 1 if e50.iloc[-1] > e200.iloc[-1] else -1, ""))
    votes.append(("Price/EMA20", 1 if c.iloc[-1] > e20.iloc[-1] else -1, ""))
    votes.append(("Price/EMA200", 1 if c.iloc[-1] > e200.iloc[-1] else -1, ""))
    ma, sd = c.rolling(20).mean(), c.rolling(20).std()
    up, lo = ma + 2 * sd, ma - 2 * sd
    votes.append(("Bollinger", 1 if c.iloc[-1] < lo.iloc[-1] else -1 if c.iloc[-1] > up.iloc[-1] else 0, ""))
    ll, hh = l.rolling(14).min(), h.rolling(14).max()
    k = 100 * (c - ll) / (hh - ll).replace(0, np.nan)
    kv = k.iloc[-1]
    votes.append(("Stochastic", 1 if kv < 20 else -1 if kv > 80 else 0, f"{kv:.0f}"))
    votes.append(("ROC10", 1 if c.iloc[-1] > c.iloc[-11] else -1, ""))
    obv = (np.sign(c.diff().fillna(0)) * v).cumsum()
    votes.append(("OBV", 1 if obv.iloc[-1] > ema(obv, 20).iloc[-1] else -1, ""))
    votes.append(("Trend7d", 1 if c.iloc[-1] > c.iloc[-8] else -1, ""))
    votes.append(("Trend30d", 1 if c.iloc[-1] > c.iloc[-31] else -1, ""))
    pv, pn = candle_pattern(df)
    votes.append(("Candle", pv, pn))
    avgv = v.rolling(20).mean().iloc[-1]
    last_green = c.iloc[-1] > df.o.iloc[-1]
    votes.append(("Volume", (1 if last_green else -1) if v.iloc[-1] > avgv else 0, ""))
    return votes, pn, r


def tradingview_votes(base):
    out = []
    try:
        from tradingview_ta import TA_Handler, Interval
        for name, itv in (("4h", Interval.INTERVAL_4_HOURS), ("1d", Interval.INTERVAL_1_DAY)):
            rec = None
            for ex in ("BINANCE", "OKX", "KUCOIN"):
                try:
                    h = TA_Handler(symbol=base + "USDT", screener="crypto", exchange=ex, interval=itv)
                    rec = h.get_analysis().summary["RECOMMENDATION"]
                    break
                except Exception:
                    continue
            if rec:
                out.append((name, rec))
    except Exception:
        pass
    return out


TV_SCORE = {"STRONG_BUY": 1.0, "BUY": 0.5, "NEUTRAL": 0, "SELL": -0.5, "STRONG_SELL": -1.0}
TV_FA = {"STRONG_BUY": "خرید قوی", "BUY": "خرید", "NEUTRAL": "خنثی", "SELL": "فروش", "STRONG_SELL": "فروش قوی"}


# ===================== اخبار و بنیادی =====================
FEEDS = [
    "https://www.coindesk.com/arc/outboundfeeds/rss/", "https://cointelegraph.com/rss", "https://decrypt.co/feed",
    "https://www.theblock.co/rss.xml", "https://bitcoinmagazine.com/.rss/full/", "https://cryptoslate.com/feed/",
    "https://beincrypto.com/feed/", "https://www.newsbtc.com/feed/", "https://bitcoinist.com/feed/",
    "https://ambcrypto.com/feed/", "https://cryptopotato.com/feed/", "https://u.today/rss",
    "https://cryptonews.com/news/feed/", "https://dailyhodl.com/feed/", "https://coingape.com/feed/",
    "https://blockworks.co/feed", "https://cryptobriefing.com/feed/", "https://thecryptobasic.com/feed/",
    "https://zycrypto.com/feed/", "https://www.coinjournal.net/feed/", "https://finbold.com/feed/",
    "https://crypto.news/feed/", "https://www.cryptoglobe.com/latest/rss", "https://cryptodaily.io/feed",
    "https://coinspeaker.com/feed/", "https://nulltx.com/feed/", "https://www.fxstreet.com/rss/crypto",
    "https://www.investing.com/rss/news_301.rss", "https://news.bitcoin.com/feed/", "https://www.cryptopolitan.com/feed/",
]
POS = ["surge", "rally", "bullish", "soar", "gain", "jump", "record high", "all-time high", "breakout", "adoption",
       "approval", "approved", "inflow", "upgrade", "rebound", "recover", "accumulat", "optimis", "rise", "rises",
       "climb", "higher", "buy", "boost", "support", "milestone", "bull "]
NEG = ["crash", "plunge", "bearish", "drop", "fall", "dump", "hack", "ban", "lawsuit", "outflow", "selloff", "sell-off",
       "decline", "fear", "liquidat", "warning", "collapse", "slump", "fraud", "tumble", "lower", "losses", "bear ",
       "risk", "sink", "slide", "resistance", "weak"]
KEYS = {"BTC": ["bitcoin", "btc"], "ETH": ["ethereum", "ether ", " eth", "eth "]}


def site_name(url):
    return urlparse(url).netloc.replace("www.", "")


def fetch_feed(url):
    try:
        r = requests.get(url, headers=UA, timeout=12)
        f = feedparser.parse(r.content)
        items = []
        for e in f.entries[:60]:
            items.append((e.get("title", "") + " . " + html.unescape(e.get("summary", ""))[:400]).lower())
        return url, items
    except Exception:
        return url, None


def news_consensus():
    urls, seen = [], set()
    for u in FEEDS:
        if site_name(u) not in seen:
            seen.add(site_name(u))
            urls.append(u)
    with ThreadPoolExecutor(max_workers=10) as ex:
        feeds = list(ex.map(fetch_feed, urls))
    res = {}
    for coin, keys in KEYS.items():
        pos, neg, neu = [], [], []
        for url, items in feeds:
            if items is None:
                continue
            scores = []
            for t in items:
                if any(k in " " + t + " " for k in keys):
                    p = sum(t.count(w) for w in POS)
                    n = sum(t.count(w) for w in NEG)
                    if p + n > 0:
                        scores.append((p - n) / (p + n))
            if not scores:
                continue
            avg = sum(scores) / len(scores)
            (pos if avg > 0.12 else neg if avg < -0.12 else neu).append(site_name(url))
        res[coin] = (pos, neg, neu)
    ok_sites = sum(1 for _, i in feeds if i is not None)
    return res, ok_sites, len(urls)


def fear_greed():
    st, d = http_json("https://api.alternative.me/fng/", {"limit": 2})
    try:
        x = d["data"]
        return int(x[0]["value"]), x[0]["value_classification"], int(x[1]["value"])
    except Exception:
        return None


def funding(base):
    st, d = http_json("https://www.okx.com/api/v5/public/funding-rate", {"instId": f"{base}-USDT-SWAP"})
    try:
        return float(d["data"][0]["fundingRate"]) * 100
    except Exception:
        return None


# ===================== نمودار =====================
def make_chart(df, base, path):
    d = df.tail(70).reset_index(drop=True)
    fig, ax = plt.subplots(figsize=(10, 6), facecolor="#111")
    ax.set_facecolor("#111")
    for i, r in d.iterrows():
        col = "#26a69a" if r.c >= r.o else "#ef5350"
        ax.vlines(i, r.l, r.h, color=col, linewidth=1)
        ax.bar(i, max(abs(r.c - r.o), r.h * 0.0005), bottom=min(r.o, r.c), color=col, width=0.7)
    e20, e50 = ema(df.c, 20).tail(70).values, ema(df.c, 50).tail(70).values
    ax.plot(e20, color="#ffd54f", linewidth=1.2, label="EMA20")
    ax.plot(e50, color="#42a5f5", linewidth=1.2, label="EMA50")
    ax.set_title(f"{base}/USDT - Daily", color="white")
    ax.tick_params(colors="#aaa")
    ax.grid(color="#333", linewidth=0.5)
    ax.legend(facecolor="#222", labelcolor="white")
    for s in ax.spines.values():
        s.set_color("#444")
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    plt.close(fig)


# ===================== گزارش روزانه =====================
def analyze(base, news, fg):
    rows, src = get_klines(base, "1d", 300, MAJOR_ORDER)
    if not rows:
        return None, None, None
    price = float(rows[-1][4])
    closed = pd.DataFrame([r[:6] for r in rows if r[7]], columns=["t", "o", "h", "l", "c", "v"])
    votes, pattern, rsi_v = technical_votes(closed)
    tp = sum(1 for x in votes if x[1] > 0)
    tn = sum(1 for x in votes if x[1] < 0)
    tz = len(votes) - tp - tn
    tech_score = sum(x[1] for x in votes) / len(votes)

    tv = tradingview_votes(base)
    tv_score = sum(TV_SCORE.get(x[1], 0) for x in tv) / len(tv) if tv else None

    pos_n, neg_n, neu_n = news[base]
    pos, neg, neu = len(pos_n), len(neg_n), len(neu_n)
    ok = pos + neg + neu
    news_score = (pos - neg) / ok if ok else 0

    comps, weights = [tech_score], [0.45]
    if tv_score is not None:
        comps.append(tv_score)
        weights.append(0.2)
    comps.append(news_score)
    weights.append(0.2)
    fg_score = 0
    if fg:
        fg_score = 0.5 if fg[0] < 25 else -0.5 if fg[0] > 75 else 0
    comps.append(fg_score)
    weights.append(0.1)
    fr = funding(base)
    fr_score = 0 if fr is None else (-0.5 if fr > 0.05 else 0.3 if fr < 0 else 0)
    comps.append(fr_score)
    weights.append(0.05)
    total = sum(c * w for c, w in zip(comps, weights)) / sum(weights)

    if total >= 0.25:
        verdict = "🟢🟢 زمان خرید (برایند مثبت)"
    elif total <= -0.25:
        verdict = "🔴🔴 زمان فروش / دوری (برایند منفی)"
    else:
        verdict = "🟡 صبر کنید / نگهدار (برایند خنثی)"

    last7 = "".join("🟩" if r.c >= r.o else "🟥" for r in closed.tail(7).itertuples())
    sup, res = closed.l.tail(30).min(), closed.h.tail(30).max()
    chg24 = (price / float(closed.c.iloc[-1]) - 1) * 100
    chg7 = (price / float(closed.c.iloc[-8]) - 1) * 100

    # برآورد امروز
    at = float(atr(closed).iloc[-1])
    shift = total * 0.3 * at
    lo_est, hi_est = price - 0.5 * at + shift, price + 0.5 * at + shift
    strength = "قوی" if abs(total) >= 0.5 else "متوسط" if abs(total) >= 0.25 else "ضعیف"
    if total >= 0.25:
        bias = f"📈 تمایل صعودی ({strength})"
    elif total <= -0.25:
        bias = f"📉 تمایل نزولی ({strength})"
    else:
        bias = "↔️ بازار بی‌جهت / رنج"
    e20v, e50v = float(ema(closed.c, 20).iloc[-1]), float(ema(closed.c, 50).iloc[-1])

    lines = [
        f"{'₿' if base == 'BTC' else '◆'} {base}  |  قیمت: {price:,.2f}$",
        f"کندل‌های ۷ روز اخیر: {last7}",
        f"الگوی کندل آخر: {pattern}",
        f"تغییر از بسته‌شدن دیروز: {chg24:+.1f}% | ۷ روز: {chg7:+.1f}%",
        f"حمایت ۳۰ روزه: {sup:,.0f}$ | مقاومت ۳۰ روزه: {res:,.0f}$",
        "",
        f"🧮 تکنیکال ({len(votes)} شاخص): 🟢{tp} مثبت  🔴{tn} منفی  ⚪{tz} خنثی  | RSI={rsi_v:.0f}",
    ]
    if tv:
        lines.append("📺 TradingView: " + " | ".join(f"{n}: {TV_FA.get(r, r)}" for n, r in tv))
    lines.append(f"📰 بنیادی/اخبار ({ok} سایت دارای خبر مرتبط): 🟢{pos} مثبت  🔴{neg} منفی  ⚪{neu} خنثی")
    if pos_n:
        lines.append("🟢 " + "، ".join(pos_n))
    if neg_n:
        lines.append("🔴 " + "، ".join(neg_n))
    if neu_n:
        lines.append("⚪ " + "، ".join(neu_n))
    if fg:
        lines.append(f"😱 شاخص ترس و طمع: {fg[0]} ({fg[1]}) | دیروز: {fg[2]}")
    if fr is not None:
        lines.append(f"💸 نرخ فاندینگ آتی: {fr:+.4f}%")
    lines.append(f"\n📌 برایند کلی: {total:+.2f}  ←  {verdict}")
    lines.append(
        f"\n🔮 برآورد امروز: {bias}\n"
        f"محدوده محتمل امروز: {lo_est:,.0f}$ تا {hi_est:,.0f}$ (بر پایه‌ی نوسان معمول ATR)\n"
        f"سطوح کلیدی: EMA20={e20v:,.0f}$ | EMA50={e50v:,.0f}$\n"
        f"عبور بالای {res:,.0f}$ = ادامه‌ی صعود | شکست زیر {sup:,.0f}$ = فشار فروش\n"
        f"(برآورد آماری است، پیش‌بینی قطعی نیست)"
    )
    path = f"/tmp/{base}_chart.png"
    make_chart(closed, base, path)
    return "\n".join(lines), path, total


def build_and_send_report():
    log("ساخت گزارش…")
    now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    news, ok_sites, n_sites = news_consensus()
    fg = fear_greed()
    parts = []
    for base in ("BTC", "ETH"):
        try:
            txt, path, _ = analyze(base, news, fg)
        except Exception:
            traceback.print_exc()
            txt, path = None, None
        if not txt:
            parts.append(f"⚠️ دریافت داده {base} ممکن نشد.")
            continue
        parts.append(txt)
        if path:
            send_photo(path, f"{base} - نمودار کندل روزانه")
    head = f"📊 گزارش و برآورد روزانه BTC و ETH\n🕘 {now} (تهران)\n🌐 {ok_sites} از {n_sites} سایت خبری پاسخ دادند\n"
    send(head + "\n\n──────────\n\n".join(parts) +
         "\n\n⚠️ این گزارش آماری است و توصیه مالی نیست. مدیریت ریسک با خودتان.")


def report_loop():
    while True:
        try:
            now = datetime.now(TZ)
            due = (now.hour == REPORT_HOUR and now.minute < 15 and last_report_date["d"] != now.date())
            if due or report_flag.is_set():
                report_flag.clear()
                last_report_date["d"] = now.date()
                build_and_send_report()
        except Exception:
            traceback.print_exc()
        time.sleep(20)


# ===================== اجرا =====================
def main():
    if not TOKEN:
        print("خطا: TELEGRAM_TOKEN تنظیم نشده است.")
        return
    for fn in (poll_commands, verifier_loop, scanner_loop, btc_loop, pattern_loop, report_loop, news_loop):
        threading.Thread(target=fn, daemon=True).start()
    if state["chat_id"] and not os.environ.get("GITHUB_ACTIONS"):
        send("✅ ربات روشن شد.")
    log("ربات در حال اجراست")
    end = time.time() + MAX_RUNTIME_MIN * 60 if MAX_RUNTIME_MIN else None
    while True:
        time.sleep(30)
        if end and time.time() > end:
            log("پایان زمان اجرا؛ اجرای بعدی جایگزین می‌شود")
            break


# ===================== تنظیمات بخش‌های اضافه (اخبار، بررسی ارز، تحلیل ۳ ساعته) =====================
HOURLY_BUY_MULT = 9.0            # خرید ۱ ساعت اخیر باید حداقل چند برابر ساعت قبل باشد
MIN_PREV_HOUR_BUY_USD = 200.0    # خرید ساعت قبل حداقل این مقدار باشد (جلوگیری از تقسیم بر تقریباً صفر)
NEWS_INTERVAL_MIN = 10
NEWS_MAX_PER_CYCLE = 5
NEWS_MIN_SCORE = 4   # 4 = فقط نارنجی و قرمز
NEWS_MAX_AGE_MIN = 120
TRANSLATE_BUDGET = 50000         # حداکثر تعداد حرف ترجمه در روز

# ===================== ترجمه (رایگان و ماشینی) =====================
_tr = {"day": None, "used": 0}


def translate_fa(text):
    text = (text or "").strip()
    if not text:
        return None
    today = datetime.now(TZ).date()
    if _tr["day"] != today:
        _tr["day"], _tr["used"] = today, 0
    if _tr["used"] + len(text) > TRANSLATE_BUDGET:
        return None
    _tr["used"] += len(text)
    # ۱) ترجمه‌ی رایگان گوگل (بدون کلید)
    st, d = http_json("https://translate.googleapis.com/translate_a/single",
                          {"client": "gtx", "sl": "en", "tl": "fa", "dt": "t", "q": text[:900]})
    try:
        if st == 200 and d:
            t = "".join(seg[0] for seg in d[0] if seg and seg[0])
            if t.strip():
                return t
    except Exception:
        pass
    # ۲) پشتیبان: MyMemory
    st, d = http_json("https://api.mymemory.translated.net/get", {"q": text[:480], "langpair": "en|fa"})
    try:
        if st == 200 and d and str(d.get("responseStatus")) == "200":
            t = d["responseData"]["translatedText"]
            if t and "MYMEMORY" not in t.upper() and t.strip().lower() != text.lower():
                return t
    except Exception:
        pass
    return None


# ===================== ۱) فیلتر ساعتی روی کوین‌های هشدار =====================
hourly_info = {}


def _buy_of(r):
    vol = r[5]
    if r[6] is not None:
        return r[6], True
    h, l, c = r[2], r[3], r[4]
    return (vol * (c - l) / (h - l) if h > l else vol * 0.5), False


def check_coin(c):
    base = c["base"]
    rows, src = get_klines(base, "1m", 140)
    if not rows:
        return None
    closed = [r for r in rows if r[7]]
    if len(closed) < 5:
        return None
    now = int(time.time() * 1000)
    cur_h = [r for r in closed if now - 3_600_000 <= r[0] < now]
    prev_h = [r for r in closed if now - 7_200_000 <= r[0] < now - 3_600_000]
    b_now = [_buy_of(r) for r in cur_h]
    b_prev = [_buy_of(r) for r in prev_h]
    buy_now = sum(x[0] for x in b_now)
    buy_prev = sum(x[0] for x in b_prev)
    if buy_prev < MIN_PREV_HOUR_BUY_USD or buy_now < HOURLY_BUY_MULT * buy_prev:
        return None
    exact_h = all(x[1] for x in b_now + b_prev)

    window = [r for r in closed if r[0] >= now - (WINDOW_MIN + 1) * 60_000]
    best = None
    for i in range(1, len(window)):
        prev, cur = window[i - 1], window[i]
        if cur[0] - prev[0] != 60_000:
            continue
        if (base, cur[0]) in seen_candles:
            continue
        pv, cv = prev[5], cur[5]
        if pv < MIN_PREV_VOL_USD or cv < pv * VOL_MULT:
            continue
        o, h, l, cl = cur[1], cur[2], cur[3], cur[4]
        if cl <= o:
            continue
        buy, exact = _buy_of(cur)
        if buy < MIN_BUY_USD or buy / cv < MIN_BUY_RATIO:
            continue
        pump = (cl - o) / o * 100
        if pump > MAX_CANDLE_PUMP_PCT:
            continue
        cand = {"ts": cur[0], "mult": cv / pv, "vol": cv, "prev": pv, "buy": buy, "exact": exact,
                "pump": pump, "price": cl}
        if best is None or cand["mult"] > best["mult"]:
            best = cand
    if best:
        best["src"] = src
        hourly_info[base] = (buy_now, buy_prev, buy_now / buy_prev, exact_h)
    return best


# ===================== ۲) بررسی ارز =====================
CG = "https://api.coingecko.com/api/v3"
hint_ids = {}


def cg(path, params=None, tries=3):
    for i in range(tries):
        st, d = http_json(CG + path, params, timeout=25)
        if st == 429:
            time.sleep(20 * (i + 1))
            continue
        return st, d
    return 429, None


def fnum(x, d=0):
    if x is None:
        return "نامشخص"
    a = abs(x)
    for lim, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if a >= lim:
            return f"{x / lim:,.2f}{suf}"
    return f"{x:,.{d}f}"


def money(x):
    return "نامشخص" if x is None else "$" + fnum(x, 2)


def price_s(x):
    if x is None:
        return "نامشخص"
    return f"${x:,.2f}" if x >= 1 else f"${x:.8g}"


def pct(x):
    return "نامشخص" if x is None else f"{x:+.1f}%"


def resolve(q):
    q = q.strip()
    ql = q.lower()
    if not ql:
        return None, []
    key = re.sub(r"\W", "", q).upper()
    if key in hint_ids:
        return hint_ids[key], []
    for cid, c in list(candidates.items()):
        if cid == ql or c["base"].lower() == ql:
            return cid, []
    st, d = cg("/search", {"query": q})
    coins = (d or {}).get("coins") or []
    if not coins:
        return None, []

    def rank(c):
        return c.get("market_cap_rank") or 10 ** 9

    exact = [c for c in coins if c.get("id") == ql or (c.get("symbol") or "").lower() == ql
             or (c.get("name") or "").lower() == ql]
    pool = sorted(exact or coins, key=rank)
    return pool[0]["id"], (pool[1:4] if len(exact) > 1 else [])


def fetch_history(cid):
    st, d = cg(f"/coins/{cid}/market_chart", {"vs_currency": "usd", "days": 365})
    if st != 200 or not d or not d.get("prices"):
        return None
    p = pd.DataFrame(d["prices"], columns=["t", "p"]).dropna()
    v = pd.DataFrame(d.get("total_volumes") or [], columns=["t", "v"]).dropna()
    if len(p) < 10:
        return None
    return p, v


def hist_stats(p):
    s = p.p.astype(float)
    ret = s.pct_change().dropna()
    dd = (s / s.cummax() - 1).min()
    hi, lo = s.max(), s.min()
    return {"hi": float(hi), "lo": float(lo), "maxdd": float(dd), "vol": float(ret.std() * 100),
            "pos": float((s.iloc[-1] - lo) / (hi - lo)) if hi > lo else 0.5, "start": float(s.iloc[0])}


CHAIN_IDS = {"ethereum": "1", "binance-smart-chain": "56", "polygon-pos": "137", "arbitrum-one": "42161",
             "optimistic-ethereum": "10", "base": "8453", "avalanche": "43114"}


def goplus_check(platforms):
    n = 0
    for plat, addr in platforms.items():
        if plat in CHAIN_IDS and addr:
            n += 1
            if n > 3:
                break
            st, d = http_json(f"https://api.gopluslabs.io/api/v1/token_security/{CHAIN_IDS[plat]}",
                                  {"contract_addresses": addr})
            try:
                if st == 200 and d and d.get("code") == 1:
                    r = (d.get("result") or {}).get(addr.lower())
                    if r:
                        return {"chain": plat, "addr": addr, "data": r}
            except Exception:
                pass
    return None


def age_years(g):
    try:
        return (datetime.now() - datetime.strptime(g[:10], "%Y-%m-%d")).days / 365.25
    except Exception:
        return None


def exch_info(d):
    tk = [t for t in (d.get("tickers") or []) if not t.get("is_anomaly") and not t.get("is_stale")]
    vols, green, tot = {}, 0.0, 0.0
    for t in tk:
        name = (t.get("market") or {}).get("name") or "?"
        v = (t.get("converted_volume") or {}).get("usd") or 0
        vols[name] = vols.get(name, 0) + v
        tot += v
        if t.get("trust_score") == "green":
            green += v
    top = sorted(vols.items(), key=lambda kv: -kv[1])[:3]
    return len(vols), top, (green / tot if tot else None), tot


def clean_desc(d):
    t = ((d.get("description") or {}).get("en") or "")
    t = re.sub(r"<[^>]+>", "", htmllib.unescape(t)).strip()
    t = re.sub(r"\s+", " ", t)
    if len(t) > 430:
        cut = t[:430]
        k = cut.rfind(". ")
        t = cut[:k + 1] if k > 150 else cut
    return t


def sec_fa(sec):
    """بخش امنیت قرارداد. خروجی: (خط‌ها، امتیاز از ۱۵، بحرانی؟، پرچم‌ها)"""
    r = sec["data"]
    lines, flags, pts, crit = [], [], 15, False

    def f(k):
        v = r.get(k)
        return "" if v is None else str(v)

    def fl(k):
        try:
            return float(f(k))
        except Exception:
            return None

    if f("is_honeypot") == "1":
        pts, crit = 0, True
        lines.append("🚨 هانی‌پات: بله (احتمال فروش‌نشدن)")
        flags.append("هانی‌پات: فروش ممکن نیست!")
    elif f("is_honeypot") == "0":
        lines.append("✅ هانی‌پات: خیر")
    bt, stx = fl("buy_tax"), fl("sell_tax")
    if bt is not None or stx is not None:
        lines.append(f"💸 مالیات خرید/فروش: {(bt or 0) * 100:.1f}% / {(stx or 0) * 100:.1f}%")
        if (stx or 0) > 0.10 or (bt or 0) > 0.10:
            pts -= 4
            flags.append("مالیات خرید/فروش بالای ۱۰٪")
        if (stx or 0) > 0.5:
            crit = True
    if f("is_open_source") == "0":
        pts -= 4
        lines.append("⚠️ کد قرارداد متن‌باز/تأییدشده نیست")
        flags.append("کد قرارداد تأییدنشده")
    elif f("is_open_source") == "1":
        lines.append("✅ کد قرارداد تأییدشده")
    if f("is_mintable") == "1":
        pts -= 3
        lines.append("⚠️ قابلیت چاپ توکن جدید (mint) دارد")
        flags.append("مالک می‌تواند توکن جدید بسازد")
    if f("hidden_owner") == "1" or f("can_take_back_ownership") == "1":
        pts -= 4
        lines.append("⚠️ مالک پنهان/قابلیت پس‌گرفتن مالکیت")
        flags.append("مالک پنهان یا امکان پس‌گرفتن مالکیت")
    owner = f("owner_address").lower()
    if owner and owner not in ("0x0000000000000000000000000000000000000000",
                               "0x000000000000000000000000000000000000dead"):
        lines.append("⚠️ قرارداد هنوز مالک فعال دارد")
    elif owner:
        lines.append("✅ مالکیت رها شده (renounced)")
    if f("transfer_pausable") == "1" or f("cannot_sell_all") == "1":
        pts -= 3
        lines.append("⚠️ امکان توقف انتقال/محدودیت فروش")
        flags.append("امکان توقف انتقال یا محدودیت فروش")
    hc = f("holder_count")
    holders = r.get("holders") or []
    try:
        top10 = sum(float(h.get("percent", 0)) for h in holders[:10]) * 100
    except Exception:
        top10 = None
    if hc:
        lines.append(f"👥 تعداد هولدر: {hc}" + (f" | ۱۰ هولدر اول: {top10:.0f}%" if top10 is not None else ""))
    if top10 is not None and top10 > 70:
        pts -= 4
        flags.append(f"تمرکز بالا: ۱۰ هولدر اول {top10:.0f}% را دارند")
    try:
        lp = r.get("lp_holders") or []
        if lp:
            locked = sum(float(h.get("percent", 0)) for h in lp if str(h.get("is_locked")) == "1") * 100
            lines.append(f"🔒 نقدینگی قفل‌شده: {locked:.0f}%")
            if locked < 50:
                flags.append("بخش زیادی از نقدینگی قفل نیست (ریسک rug pull)")
    except Exception:
        pass
    return lines, max(0, pts), crit, flags


def analyze_coin(d, hist, sec):
    md = d.get("market_data") or {}

    def usd(k):
        return (md.get(k) or {}).get("usd")

    mcap, vol, fdv = usd("market_cap"), usd("total_volume"), usd("fully_diluted_valuation")
    items, flags = [], []

    def add(name, pts, mx, note):
        items.append((name, pts, mx, note))

    yrs = age_years(d.get("genesis_date") or "")
    if yrs is None:
        add("سن پروژه", 0, 10, "تاریخ شروع نامشخص")
    else:
        p = 10 if yrs >= 3 else 6 if yrs >= 1 else 3 if yrs >= 0.5 else 0
        add("سن پروژه", p, 10, f"{yrs:.1f} سال")
        if yrs < 0.5:
            flags.append("پروژه کمتر از ۶ ماه عمر دارد")

    rank = d.get("market_cap_rank")
    p = 15 if rank and rank <= 100 else 11 if rank and rank <= 300 else 6 if rank and rank <= 1000 else 0
    add("رتبه بازار", p, 15, f"#{rank}" if rank else "رتبه ندارد")
    if not rank or rank > 1000:
        flags.append("رتبه بازار ضعیف یا بدون رتبه")

    if mcap and mcap > 0 and vol is not None:
        r = vol / mcap
        if 0.02 <= r <= 0.5:
            p = 10
        elif 0.005 <= r < 0.02:
            p = 6
        elif 0.5 < r <= 1.5:
            p = 5
        elif r > 1.5:
            p = 1
            flags.append("حجم معاملات نسبت به ارزش بازار غیرعادی است (احتمال حجم‌سازی/پامپ)")
        else:
            p = 2
            flags.append("حجم معاملات بسیار کم است (نقدشوندگی ضعیف)")
        add("نقدشوندگی", p, 10, f"حجم/ارزش بازار = {r * 100:.1f}%")
    else:
        add("نقدشوندگی", 0, 10, "ارزش بازار تأییدنشده")
        flags.append("ارزش بازار تأییدنشده")

    n_ex, top, green, _ = exch_info(d)
    p = 8 if n_ex >= 20 else 6 if n_ex >= 8 else 4 if n_ex >= 4 else 0
    if green is not None and green >= 0.5:
        p += 5
    add("صرافی‌ها", p, 13, f"{n_ex}+ صرافی" + (f" | سهم صرافی‌های معتبر {green * 100:.0f}%" if green is not None else ""))
    if n_ex < 4:
        flags.append("در کمتر از ۴ صرافی لیست است")

    circ, tot_s, max_s = md.get("circulating_supply"), md.get("total_supply"), md.get("max_supply")
    base_s = max_s or tot_s
    p, note = 0, []
    if circ and base_s:
        ratio = circ / base_s * 100
        p += 6 if ratio >= 70 else 4 if ratio >= 40 else 2 if ratio >= 20 else 0
        note.append(f"{ratio:.0f}% در گردش")
        if ratio < 20:
            flags.append("کمتر از ۲۰٪ عرضه در گردش است (ریسک آنلاک و ریزش)")
    else:
        note.append("ساپلای نامشخص")
        flags.append("ساپلای نامشخص")
    if fdv and mcap:
        fr = fdv / mcap
        p += 4 if fr <= 1.5 else 2 if fr <= 3 else 1 if fr <= 5 else 0
        note.append(f"FDV/ارزش بازار = {fr:.1f}")
        if fr > 5:
            flags.append("ارزش کاملاً رقیق‌شده چندبرابر ارزش بازار فعلی است")
    else:
        p += 1
    add("توکنومیکس", p, 10, " | ".join(note))

    dev = d.get("developer_data") or {}
    gh = [x for x in ((d.get("links") or {}).get("repos_url") or {}).get("github") or [] if x]
    if not gh:
        add("توسعه (گیت‌هاب)", 0, 15, "گیت‌هاب ثبت نشده")
        flags.append("کد متن‌باز/گیت‌هاب ثبت نشده")
    else:
        cm = dev.get("commit_count_4_weeks") or 0
        p = 15 if cm >= 40 else 11 if cm >= 10 else 6 if cm >= 1 else 3
        add("توسعه (گیت‌هاب)", p, 15, f"{cm} کامیت در ۴ هفته اخیر")
        if cm == 0:
            flags.append("گیت‌هاب در ۴ هفته اخیر فعالیتی نداشته")

    com = d.get("community_data") or {}
    tw = com.get("twitter_followers") or 0
    sv = d.get("sentiment_votes_up_percentage")
    p = 5 if tw >= 100000 else 3 if tw >= 10000 else 1 if tw >= 1000 else 0
    p += 0 if sv is None else 5 if sv >= 70 else 3 if sv >= 55 else 1
    add("جامعه", p, 10, f"توییتر {fnum(tw)} | رأی مثبت {sv:.0f}%" if sv is not None else f"توییتر {fnum(tw)}")
    if tw < 1000:
        flags.append("جامعه‌ی توییتری بسیار کوچک")

    links = d.get("links") or {}
    p = 0
    p += 3 if [h for h in links.get("homepage") or [] if h] else 0
    p += 3 if links.get("whitepaper") else 0
    p += 2 if [b for b in links.get("blockchain_site") or [] if b] else 0
    p += 2 if d.get("categories") else 0
    add("شفافیت", p, 10, "وب‌سایت/وایت‌پیپر/اکسپلورر/دسته‌بندی")

    if hist:
        hs = hist_stats(hist[0])
        p = 5 if hs["maxdd"] >= -0.6 else 2 if hs["maxdd"] >= -0.85 else 0
        add("ثبات قیمت (۱ سال)", p, 5, f"بیشترین افت: {hs['maxdd'] * 100:.0f}%")
        if hs["maxdd"] < -0.85:
            flags.append("افت بیش از ۸۵٪ در یک سال اخیر")

    crit = False
    sec_lines = None
    if sec:
        sec_lines, p, crit, sflags = sec_fa(sec)
        add("امنیت قرارداد", p, 15, "")
        flags += sflags

    ath = usd("ath")
    athc = (md.get("ath_change_percentage") or {}).get("usd")
    if athc is not None and athc <= -95:
        flags.append("بیش از ۹۵٪ پایین‌تر از سقف تاریخی")

    tot = sum(i[1] for i in items)
    mx = sum(i[2] for i in items)
    score = tot / mx * 100 if mx else 0
    if crit:
        verdict = "🚨 خطر شدید (نشانه‌های کلاهبرداری/قفل‌شدن فروش)"
    elif score >= 70:
        verdict = "🟢 بنیه‌ی نسبتاً قوی"
    elif score >= 45:
        verdict = "🟡 متوسط؛ نیازمند بررسی بیشتر"
    else:
        verdict = "🔴 پرریسک (شبیه شیت‌کوین)"
    return {"items": items, "flags": flags, "score": score, "verdict": verdict, "n_ex": n_ex, "top": top,
            "green": green, "sec_lines": sec_lines}


def build_report(cid, d, hist, sec, desc_fa, desc_en):
    md = d.get("market_data") or {}

    def usd(k):
        return (md.get(k) or {}).get("usd")

    def per(k):
        return md.get(k)

    a = analyze_coin(d, hist, sec)
    name, sym = d.get("name"), (d.get("symbol") or "").upper()
    links = d.get("links") or {}
    home = next((h for h in links.get("homepage") or [] if h), None)
    gh = next((h for h in ((links.get("repos_url") or {}).get("github") or []) if h), None)
    tw = links.get("twitter_screen_name")
    expl = next((b for b in links.get("blockchain_site") or [] if b), None)
    yrs = age_years(d.get("genesis_date") or "")
    cats = "، ".join((d.get("categories") or [])[:4]) or "نامشخص"

    s1 = [f"🔬 بررسی کامل: {name} ({sym})",
          f"🏅 رتبه بازار: {('#' + str(d.get('market_cap_rank'))) if d.get('market_cap_rank') else 'ندارد'}",
          f"🗂 دسته‌ها: {cats}",
          f"📅 شروع: {d.get('genesis_date') or 'نامشخص'}" + (f" (سن {yrs:.1f} سال)" if yrs is not None else "")]
    if desc_en:
        s1.append("\n📖 درباره‌ی پروژه" + (" (ترجمه‌ی ماشینی):" if desc_fa else " (انگلیسی):"))
        s1.append(desc_fa or desc_en)
    else:
        s1.append("\n📖 توضیحی برای پروژه ثبت نشده (نشانه‌ی ضعف شفافیت)")
    ln = ["\n🔗 لینک‌ها:"]
    if home:
        ln.append(f"🌐 {home}")
    if tw:
        ln.append(f"🐦 https://x.com/{tw}")
    if gh:
        ln.append(f"💻 {gh}")
    if links.get("whitepaper"):
        ln.append(f"📄 {links['whitepaper']}")
    if expl:
        ln.append(f"🔎 {expl}")
    ln.append(f"🦎 https://www.coingecko.com/en/coins/{cid}")
    s1.append("\n".join(ln))

    mcap, vol, fdv = usd("market_cap"), usd("total_volume"), usd("fully_diluted_valuation")
    circ, tots, mx = md.get("circulating_supply"), md.get("total_supply"), md.get("max_supply")
    s2 = ["💰 ارزش‌گذاری",
          f"قیمت: {price_s(usd('current_price'))}",
          f"ارزش بازار: {money(mcap)} | FDV: {money(fdv)}",
          f"حجم ۲۴س: {money(vol)}" + (f" ({vol / mcap * 100:.1f}% ارزش بازار)" if mcap and vol is not None else ""),
          f"عرضه: در گردش {fnum(circ)} | کل {fnum(tots)} | سقف {fnum(mx) if mx else 'نامحدود/نامشخص'}"]
    ath, atl = usd("ath"), usd("atl")
    athd = ((md.get("ath_date") or {}).get("usd") or "")[:10]
    atld = ((md.get("atl_date") or {}).get("usd") or "")[:10]
    athc = (md.get("ath_change_percentage") or {}).get("usd")
    atlc = (md.get("atl_change_percentage") or {}).get("usd")
    s2.append("\n📜 تاریخچه‌ی قیمت")
    s2.append(f"سقف تاریخی: {price_s(ath)} ({athd}) | الان {pct(athc)} نسبت به سقف")
    s2.append(f"کف تاریخی: {price_s(atl)} ({atld}) | " + (f"{atlc / 100 + 1:,.1f} برابر کف" if atlc is not None else ""))
    s2.append(f"تغییر: ۲۴س {pct(per('price_change_percentage_24h'))} | ۷روز {pct(per('price_change_percentage_7d'))} | "
              f"۳۰روز {pct(per('price_change_percentage_30d'))} | ۲۰۰روز {pct(per('price_change_percentage_200d'))} | "
              f"۱سال {pct(per('price_change_percentage_1y'))}")
    if hist:
        hs = hist_stats(hist[0])
        s2.append(f"۱ سال اخیر: بالاترین {price_s(hs['hi'])} | پایین‌ترین {price_s(hs['lo'])} | "
                  f"بیشترین افت {hs['maxdd'] * 100:.0f}% | نوسان روزانه ≈ {hs['vol']:.1f}%")
        s2.append(f"موقعیت فعلی در بازه‌ی ۱ ساله: {hs['pos'] * 100:.0f}% (۰ = کف، ۱۰۰ = سقف)")

    s3 = ["🏦 صرافی‌ها"]
    top = ", ".join(f"{n} ({money(v)})" for n, v in a["top"]) or "نامشخص"
    s3.append(f"{a['n_ex']}+ صرافی | بزرگ‌ترین بازارها: {top}")
    dev = d.get("developer_data") or {}
    com = d.get("community_data") or {}
    s3.append("\n🛠 توسعه: " + (f"ستاره {fnum(dev.get('stars'))} | فورک {fnum(dev.get('forks'))} | "
                               f"کامیت ۴ هفته {dev.get('commit_count_4_weeks')} | مشارکت‌کننده {dev.get('pull_request_contributors')}"
                               if gh else "گیت‌هاب ثبت نشده"))
    s3.append(f"👥 جامعه: توییتر {fnum(com.get('twitter_followers'))} | ردیت {fnum(com.get('reddit_subscribers'))} | "
              f"تلگرام {fnum(com.get('telegram_channel_user_count'))}")
    if a["sec_lines"]:
        s3.append("\n🛡 امنیت قرارداد (GoPlus):\n" + "\n".join(a["sec_lines"]))
    else:
        plats = {k: v for k, v in (d.get("platforms") or {}).items() if k and v}
        if plats:
            plat, addr = next(iter(plats.items()))
            extra = f"https://rugcheck.xyz/tokens/{addr}" if plat == "solana" else f"https://dexscreener.com/search?q={addr}"
            s3.append(f"\n🛡 قرارداد ({plat}): {addr}\nبررسی دستی امنیت: {extra}")
        else:
            s3.append("\n🛡 قرارداد توکن ندارد (شبکه‌ی مستقل) یا اطلاعاتی ثبت نشده")

    s4 = [f"🧮 امتیاز ارزندگی: {a['score']:.0f} از ۱۰۰", f"نتیجه: {a['verdict']}", ""]
    for nm, p, mx_, note in a["items"]:
        r = p / mx_ if mx_ else 0
        ic = "✅" if r >= 0.7 else "⚠️" if r >= 0.35 else "❌"
        s4.append(f"{ic} {nm}: {p}/{mx_}" + (f" — {note}" if note else ""))
    if a["flags"]:
        s4.append("\n🚩 پرچم‌های قرمز:")
        s4 += [f"• {f}" for f in a["flags"]]
    s4.append("\nℹ️ داده‌ها از CoinGecko و GoPlus است. تیم پروژه، قراردادهای غیر EVM و اخبار پشت‌پرده بررسی نمی‌شود. "
              "این امتیاز آماری است و توصیه‌ی سرمایه‌گذاری نیست؛ قبل از خرید خودتان هم تحقیق کنید.")
    return ["\n".join(s1), "\n".join(s2), "\n".join(s3), "\n".join(s4)]


def make_coin_chart(hist, title, path):
    p, v = hist
    p = p.copy()
    p["d"] = pd.to_datetime(p.t, unit="ms")
    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(10, 6.5), facecolor="#111", gridspec_kw={"height_ratios": [3, 1]},
                                  sharex=True)
    for a_ in (ax, ax2):
        a_.set_facecolor("#111")
        a_.tick_params(colors="#aaa")
        a_.grid(color="#333", linewidth=0.5)
        for s in a_.spines.values():
            s.set_color("#444")
    ax.plot(p.d, p.p, color="#42a5f5", linewidth=1.5)
    ax.fill_between(p.d, p.p, p.p.min(), color="#42a5f5", alpha=0.12)
    if p.p.max() / max(p.p.min(), 1e-18) > 20:
        ax.set_yscale("log")
    ax.set_title(f"{title} - 1Y price (USD)", color="white")
    if len(v):
        v = v.copy()
        v["d"] = pd.to_datetime(v.t, unit="ms")
        ax2.bar(v.d, v.v, color="#888", width=0.8)
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    plt.close(fig)


def research(q):
    send(f"⏳ در حال بررسی «{q}» … (حدود ۳۰ ثانیه)")
    cid, alts = resolve(q)
    if not cid:
        send("❌ ارزی پیدا نشد. نماد انگلیسی یا اسم کامل را بنویسید (مثلاً /coin pepe).")
        return
    st, d = cg(f"/coins/{cid}", {"localization": "false", "tickers": "true", "market_data": "true",
                                  "community_data": "true", "developer_data": "true", "sparkline": "false"})
    if st != 200 or not d:
        send("⚠️ دریافت اطلاعات از CoinGecko ناموفق بود (محدودیت درخواست). چند دقیقه بعد دوباره تلاش کنید.")
        return
    hist = fetch_history(cid)
    plats = {k: v for k, v in (d.get("platforms") or {}).items() if k and v}
    sec = goplus_check(plats)
    desc_en = clean_desc(d)
    desc_fa = translate_fa(desc_en) if desc_en else None
    sections = build_report(cid, d, hist, sec, desc_fa, desc_en)
    if hist:
        try:
            path = f"/tmp/coin_{re.sub(r'[^a-z0-9]', '', cid)}.png"
            make_coin_chart(hist, f"{d.get('name')} ({(d.get('symbol') or '').upper()})", path)
            send_photo(path, f"{d.get('name')} - نمودار ۱ ساله")
        except Exception:
            traceback.print_exc()
    for s in sections:
        send(s)
    if alts:
        send("ℹ️ چند ارز با این نام/نماد وجود دارد (ممکن است جعلی باشند). بالاترین رتبه را بررسی کردم. "
                 "برای بقیه این‌ها را بفرستید:\n" + "\n".join(f"/coin {a['id']}  ({a.get('name')})" for a in alts))


# ===================== ۳) اخبار مهم اقتصادی =====================
INV = "https://www.investing.com/rss/"
NEWS_FEEDS = [
    ("Investing.com", INV + "news.rss"), ("Investing.com", INV + "news_1.rss"), ("Investing.com", INV + "news_11.rss"),
    ("Investing.com", INV + "news_14.rss"), ("Investing.com", INV + "news_25.rss"), ("Investing.com", INV + "news_95.rss"),
    ("Bloomberg", "https://feeds.bloomberg.com/markets/news.rss"),
    ("Bloomberg", "https://feeds.bloomberg.com/economics/news.rss"),
    ("Wall Street Journal", "https://feeds.a.dj.com/rss/RSSMarketsMain.xml"),
    ("Wall Street Journal", "https://feeds.a.dj.com/rss/WSJcomUSBusiness.xml"),
    ("Wall Street Journal", "https://feeds.a.dj.com/rss/RSSWorldNews.xml"),
    ("CNBC", "https://www.cnbc.com/id/100003114/device/rss/rss.html"),
    ("CNBC", "https://www.cnbc.com/id/20910258/device/rss/rss.html"),
    ("CNBC", "https://www.cnbc.com/id/10000664/device/rss/rss.html"),
    ("CNBC", "https://www.cnbc.com/id/19836768/device/rss/rss.html"),
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_marketpulse"),
    ("Financial Times", "https://www.ft.com/rss/home"),
    ("The Economist", "https://www.economist.com/finance-and-economics/rss.xml"),
    ("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml"),
    ("ECB", "https://www.ecb.europa.eu/rss/press.html"),
    ("BBC Business", "https://feeds.bbci.co.uk/news/business/rss.xml"),
    ("OilPrice.com", "https://oilprice.com/rss/main"),
]
OFFICIAL = {"Federal Reserve", "ECB"}
EXCL = re.compile(r"\b(podcast|sponsored|webinar|horoscope|credit card|mortgage rates today|how to|opinion:)\b", re.I)


def R(p):
    return re.compile(p, re.I)


RULES = [
    (R(r"\b(fomc|federal reserve|the fed|powell|fed chair|rate decision)\b"), 3, {"USD", "CRYPTO", "GOLD", "STOCKS"},
     "تصمیم و سخنان فدرال رزرو معمولاً بیشترین اثر را روی دلار، طلا و کریپتو دارد."),
    (R(r"\b(rate cuts?|cuts? rates|lower rates|dovish)\b"), 3, {"CRYPTO", "GOLD", "STOCKS"},
     "کاهش نرخ بهره معمولاً برای کریپتو، بورس و طلا مثبت است."),
    (R(r"\b(rate hikes?|raises? rates|hawkish|higher for longer)\b"), 3, {"CRYPTO", "GOLD", "STOCKS", "USD"},
     "افزایش نرخ یا لحن سخت‌گیرانه معمولاً به کریپتو و بورس فشار می‌آورد و دلار را تقویت می‌کند."),
    (R(r"\b(cpi|inflation|pce|ppi)\b"), 3, {"USD", "CRYPTO", "GOLD"},
     "تورم بالاتر از انتظار یعنی احتمال سخت‌گیری بیشتر بانک مرکزی (فشار روی کریپتو)؛ پایین‌تر از انتظار معمولاً مثبت است."),
    (R(r"\b(non-?farm|payrolls?|jobs report|unemployment rate|jobless claims)\b"), 3, {"USD", "CRYPTO", "GOLD", "STOCKS"},
     "آمار اشتغال روی انتظار نرخ بهره و ارزش دلار اثر می‌گذارد."),
    (R(r"\b(gdp|recession|retail sales|ism|pmi)\b"), 2, {"STOCKS", "USD"},
     "آمار رشد و رکود روی ریسک‌پذیری کل بازارها اثر دارد."),
    (R(r"\b(treasury yields?|bond yields?|10-year yield|dollar index|dxy)\b"), 2, {"USD", "GOLD", "CRYPTO"},
     "رشد بازده اوراق و دلار معمولاً به طلا و کریپتو فشار می‌آورد."),
    (R(r"\b(bitcoin|crypto(currency)?|ethereum|stablecoins?|spot etf|coinbase|binance|btc)\b"), 3, {"CRYPTO"},
     "خبر مستقیم بازار کریپتو."),
    (R(r"\b(gold|bullion|safe[- ]haven|xau)\b"), 3, {"GOLD"}, "خبر مستقیم بازار طلا."),
    (R(r"\b(oil|crude|brent|wti|opec\+?|refiner(y|ies)|natural gas|lng|eia|oil inventories|hormuz)\b"), 3, {"OIL"},
     "نفت روی تورم و ارزش دلار و در نتیجه بازارهای ریسکی اثر می‌گذارد."),
    (R(r"\b(war|missiles?|airstrikes?|ceasefire|invasion|sanctions?|tariffs?|trade war|embargo)\b"), 3, {"GEO", "GOLD", "OIL"},
     "تنش ژئوپلیتیک معمولاً طلا و دلار را بالا می‌برد و دارایی‌های ریسکی را ناپایدار می‌کند."),
    (R(r"\b(iran|israel|russia|ukraine|china|taiwan|north korea|houthis?|red sea)\b"), 1, {"GEO"}, None),
    (R(r"\b(stocks plunge|market crash|sell-?off|circuit breaker|vix|bank run|bank failure|default|debt ceiling|shutdown|bailout)\b"),
     3, {"STOCKS", "CRYPTO"}, "ریزش یا بحران در بازارهای مالی معمولاً کریپتو را هم تحت فشار می‌گذارد."),
    (R(r"\b(s&p 500|nasdaq|dow jones|wall street)\b"), 1, {"STOCKS"}, None),
    (R(r"\b(yen|boj|bank of japan|ecb|lagarde|bank of england|pboc|yuan|currency intervention|devaluation)\b"), 2, {"USD"},
     "تصمیم سایر بانک‌های مرکزی و ارزها روی دلار و جریان نقدینگی جهانی اثر دارد."),
]
TAG_FA = {"CRYPTO": "🪙 کریپتو", "GOLD": "🥇 طلا", "OIL": "🛢 نفت", "USD": "💵 دلار/ارز", "STOCKS": "📈 بورس",
          "GEO": "🌍 ژئوپلیتیک"}


def score_news(it):
    title = it["title"]
    summ = it["sum"]
    if EXCL.search(title):
        return 0, set(), None
    score, tags, note, best = 0, set(), None, 0
    for rx, w, tg, nt in RULES:
        if rx.search(title):
            score += w
            tags |= tg
            if nt and w > best:
                best, note = w, nt
        elif w >= 2 and rx.search(summ):
            score += 1
            tags |= tg
    if it["src"] in OFFICIAL:
        score += 3
    return score, tags, note


def fetch_news_feed(item):
    name, url = item
    try:
        r = requests.get(url, headers=UA, timeout=12)
        if r.status_code != 200:
            return name, url, None
        f = feedparser.parse(r.content)
        out = []
        for e in f.entries[:40]:
            title = htmllib.unescape((e.get("title") or "").strip())
            link = e.get("link") or ""
            ts = None
            for k in ("published_parsed", "updated_parsed"):
                if e.get(k):
                    ts = calendar.timegm(e[k])
                    break
            summ = re.sub(r"<[^>]+>", " ", htmllib.unescape(e.get("summary", "") or ""))[:300]
            if title:
                out.append({"src": name, "title": title, "link": link, "ts": ts, "sum": summ})
        return name, url, out
    except Exception:
        return name, url, None


def collect_news():
    with ThreadPoolExecutor(max_workers=10) as ex:
        res = list(ex.map(fetch_news_feed, NEWS_FEEDS))
    items, ok = [], 0
    for name, url, out in res:
        if out is None:
            continue
        ok += 1
        for it in out:
            sc, tags, note = score_news(it)
            it["score"], it["tags"], it["note"] = sc, tags, note
            items.append(it)
    return items, ok, len(NEWS_FEEDS)


def news_key(it):
    return (it["link"] or it["title"]).lower()[:160]


def level(sc):
    return "🔴 بسیار مهم" if sc >= 6 else "🟠 مهم" if sc >= 4 else "🟡 قابل توجه"


def fmt_news(it, translate=True):
    t = datetime.fromtimestamp(it["ts"], TZ).strftime("%H:%M") if it["ts"] else "—"
    tags = "  ".join(TAG_FA[x] for x in sorted(it["tags"]) if x in TAG_FA)
    lines = [f"📰 {level(it['score'])}" + (f" | {tags}" if tags else ""), it["title"]]
    if translate:
        fa = translate_fa(it["title"])
        if fa:
            lines.append(f"ترجمه: {fa}")
    lines.append(f"🏛 {it['src']} | ⏱ {t}")
    if it["note"]:
        lines.append(f"💡 {it['note']}")
    if it["link"]:
        lines.append(f"🔗 {it['link']}")
    return "\n".join(lines)


news_seen = set()


def news_loop():
    first = True
    time.sleep(45)
    while True:
        try:
            items, ok, n = collect_news()
            now = time.time()
            fresh = []
            for it in items:
                k = news_key(it)
                if k in news_seen:
                    continue
                news_seen.add(k)
                if first:
                    continue    # دور اول فقط حافظه را پر می‌کند تا خبرهای قدیمی دوباره نیاید
                if it["score"] < NEWS_MIN_SCORE or not it["ts"]:
                    continue
                if now - it["ts"] > NEWS_MAX_AGE_MIN * 60:
                    continue
                fresh.append(it)
            first = False
            fresh.sort(key=lambda x: (-x["score"], -(x["ts"] or 0)))
            for it in fresh[:NEWS_MAX_PER_CYCLE]:
                send(fmt_news(it))
            if len(fresh) > NEWS_MAX_PER_CYCLE:
                send(f"ℹ️ {len(fresh) - NEWS_MAX_PER_CYCLE} خبر مهم دیگر هم بود. برای دیدن همه‌ی مهم‌ترین‌های ۱۲ ساعت اخیر /news را بفرستید.")
            if len(news_seen) > 20000:
                news_seen.clear()
        except Exception:
            traceback.print_exc()
        time.sleep(NEWS_INTERVAL_MIN * 60)


def news_now():
    send("⏳ در حال جمع‌آوری اخبار …")
    items, ok, n = collect_news()
    now = time.time()
    sel = [i for i in items if i["score"] >= NEWS_MIN_SCORE and i["ts"] and now - i["ts"] <= 12 * 3600]
    seen, uniq = set(), []
    for i in sorted(sel, key=lambda x: (-x["score"], -x["ts"])):
        k = re.sub(r"\W", "", i["title"].lower())[:80]
        if k in seen:
            continue
        seen.add(k)
        uniq.append(i)
    send(f"📰 مهم‌ترین اخبار اقتصادی ۱۲ ساعت اخیر\n🌐 {ok} از {n} منبع پاسخ دادند | {len(uniq)} خبر مهم")
    for i in uniq[:8]:
        send(fmt_news(i, translate=False))
    if not uniq:
        send("خبر مهمی پیدا نشد (یا منابع پاسخ ندادند).")


# ===================== ۴) تحلیل ۳ ساعته (دستور /analysis) =====================
ANALYSIS_TOP_N = 15
ANALYSIS_EXTRA_IDS = ["floki"]
ANALYSIS_NEWS_SITES = 20
SKIP_NAME = re.compile(r"wrapped|staked|bridged|tokenized|treasury|restaked", re.I)
AMBIG_SYM = {"link", "near", "dot", "ton", "sui", "hype", "ena", "op", "arb", "pol", "uni", "ape", "one", "cro",
             "fil", "atom", "algo"}
_analysis_lock = threading.Lock()


def pc(c, k):
    v = c.get("price_change_percentage_" + k + "_in_currency")
    if v is None and k == "24h":
        v = c.get("price_change_percentage_24h")
    return v


def get_markets(ids=None, per_page=100):
    params = {"vs_currency": "usd", "order": "market_cap_desc", "per_page": per_page, "page": 1,
              "price_change_percentage": "1h,24h,7d", "sparkline": "false"}
    if ids:
        params["ids"] = ",".join(ids)
    st, d = cg("/coins/markets", params)
    return d if st == 200 and isinstance(d, list) else []


def is_real_coin(c):
    sym = (c.get("symbol") or "").lower()
    return not (sym in STABLES or "usd" in sym or SKIP_NAME.search(c.get("name") or ""))


def tf_df(rows):
    rr = [r[:6] for r in rows if r[7]]
    return pd.DataFrame(rr, columns=["t", "o", "h", "l", "c", "v"])


def agg15(rows):
    """کندل‌های ۱ دقیقه‌ای را به ۱۵ دقیقه‌ای تبدیل می‌کند"""
    buckets = {}
    for r in sorted(rows, key=lambda x: x[0]):
        if not r[7]:
            continue
        k = r[0] // 900000
        b = buckets.get(k)
        if b is None:
            buckets[k] = {"o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5]}
        else:
            b["h"] = max(b["h"], r[2])
            b["l"] = min(b["l"], r[3])
            b["c"] = r[4]
            b["v"] += r[5]
    return [buckets[k] for k in sorted(buckets)]


def tv_multi(sym):
    out = []
    try:
        from tradingview_ta import TA_Handler, Interval
        for name, itv in (("15m", Interval.INTERVAL_15_MINUTES), ("1h", Interval.INTERVAL_1_HOUR),
                          ("4h", Interval.INTERVAL_4_HOURS)):
            rec = None
            for ex in ("BINANCE", "KUCOIN"):
                try:
                    h = TA_Handler(symbol=sym + "USDT", screener="crypto", exchange=ex, interval=itv)
                    rec = h.get_analysis().summary["RECOMMENDATION"]
                    break
                except Exception:
                    continue
            if rec:
                out.append((name, rec))
    except Exception:
        pass
    return out


def analysis_feeds():
    urls, seen = [], set()
    for u in FEEDS:
        s = site_name(u)
        if s in seen:
            continue
        seen.add(s)
        urls.append(u)
        if len(urls) >= ANALYSIS_NEWS_SITES:
            break
    with ThreadPoolExecutor(max_workers=10) as ex:
        res = list(ex.map(fetch_feed, urls))
    return [(site_name(u), items) for u, items in res if items is not None], len(urls)


def news_for(c, feeds):
    name = (c.get("name") or "").lower().strip()
    sym = (c.get("symbol") or "").lower()
    keys = []
    if len(name) >= 3:
        keys.append(name)
    if len(sym) >= 3 and sym not in AMBIG_SYM:
        keys.append(sym)
    if not keys:
        return 0, 0, 0
    rx = re.compile(r"\b(" + "|".join(re.escape(k) for k in keys) + r")\b")
    pos = neg = neu = 0
    for site, items in feeds:
        sc = []
        for t in items:
            if rx.search(t):
                p = sum(t.count(w) for w in POS)
                n = sum(t.count(w) for w in NEG)
                if p + n > 0:
                    sc.append((p - n) / (p + n))
        if not sc:
            continue
        avg = sum(sc) / len(sc)
        if avg > 0.12:
            pos += 1
        elif avg < -0.12:
            neg += 1
        else:
            neu += 1
    return pos, neg, neu


def candles_emoji(rows):
    return "".join("🟩" if r["c"] >= r["o"] else "🟥" for r in rows)


def short_analysis(c, feeds, mkt_score):
    sym = (c.get("symbol") or "").upper()
    r = {"sym": sym, "name": c.get("name") or sym, "price": c.get("current_price"), "c1h": pc(c, "1h"),
         "c24": pc(c, "24h"), "c7": pc(c, "7d"), "ok": False, "df": None}
    r["news"] = news_for(c, feeds)
    coin_nosrc.pop(sym, None)
    rows1h, _ = get_klines(sym, "1h", 100, MAJOR_ORDER)
    coin_nosrc.pop(sym, None)
    rows1m, _ = get_klines(sym, "1m", 200, MAJOR_ORDER)
    if not rows1h:
        return r
    df = tf_df(rows1h)
    if len(df) < 35:
        return r
    votes, pattern, rsi_v = technical_votes(df)
    price = float(rows1h[-1][4])
    atr1 = float(atr(df).iloc[-1])
    if not atr1 or np.isnan(atr1):
        atr1 = float((df.h - df.l).tail(14).mean())
    tp = sum(1 for x in votes if x[1] > 0)
    tn = sum(1 for x in votes if x[1] < 0)
    tech_score = sum(x[1] for x in votes) / len(votes)

    a15 = agg15(rows1m)[-12:] if rows1m else []
    if len(a15) >= 6:
        chg3 = (a15[-1]["c"] / a15[0]["o"] - 1) * 100
    else:
        chg3 = (float(df.c.iloc[-1]) / float(df.c.iloc[-4]) - 1) * 100
    atr_pct = atr1 / price * 100 if price else 0
    mom = float(np.clip(chg3 / (1.5 * atr_pct), -1, 1)) if atr_pct else 0.0

    tv = tv_multi(sym)
    tv_score = sum(TV_SCORE.get(x[1], 0) for x in tv) / len(tv) if tv else None
    pos, neg, neu = r["news"]
    nn = pos + neg + neu
    ns = (pos - neg) / nn if nn else None

    comps = [(tech_score, 0.40), (mom, 0.15), (mkt_score, 0.10)]
    if tv_score is not None:
        comps.append((tv_score, 0.20))
    if ns is not None:
        comps.append((ns, 0.15))
    total = sum(v * w for v, w in comps) / sum(w for _, w in comps)

    v = df.v.astype(float)
    last3 = float(v.iloc[-3:].sum())
    prev_sums = v.rolling(3).sum().iloc[-27:-3]
    base_v = float(prev_sums.mean()) if len(prev_sums.dropna()) else 0.0
    vol_ratio = last3 / base_v if base_v > 0 else None

    half = 0.87 * atr1
    shift = total * 0.5 * atr1
    r.update({"ok": True, "df": df, "price": price, "tp": tp, "tn": tn, "tz": len(votes) - tp - tn, "rsi": rsi_v,
              "pattern": pattern, "tv": tv, "chg3": chg3, "total": total, "vol_ratio": vol_ratio,
              "e1h": candles_emoji([{"o": a.o, "c": a.c} for a in df.tail(12).itertuples()]),
              "e15": candles_emoji(a15),
              "lo": price - half + shift, "hi": price + half + shift,
              "sup": float(df.l.tail(12).min()), "res": float(df.h.tail(12).max())})
    return r


def verdict_s(t):
    if t >= 0.5:
        return "📈 صعودی (قوی)"
    if t >= 0.25:
        return "📈 صعودی (متوسط)"
    if t <= -0.5:
        return "📉 نزولی (قوی)"
    if t <= -0.25:
        return "📉 نزولی (متوسط)"
    return "↔️ خنثی / رنج"


def fmt_short(r):
    head = r["sym"] + " | " + price_s(r["price"]) + " | ۱س " + pct(r["c1h"]) + " | ۲۴س " + pct(r["c24"])
    if not r["ok"]:
        return head + "\n⚠️ کندل این ارز از صرافی‌ها دریافت نشد (فقط داده‌ی CoinGecko)."
    tvs = " | ".join(x[0] + ": " + TV_FA.get(x[1], x[1]) for x in r["tv"]) or "نامشخص"
    pos, neg, neu = r["news"]
    nn = pos + neg + neu
    news_s = ("🟢" + str(pos) + " 🔴" + str(neg) + " ⚪" + str(neu)) if nn else "خبری یافت نشد"
    vr = "" if r["vol_ratio"] is None else " | حجم ۳ساعت اخیر " + format(r["vol_ratio"], ".1f") + " برابر معمول"
    lines = [
        head,
        "🕯 ۳ ساعت اخیر (هر ۱۵ دقیقه): " + (r["e15"] or "—") + " (" + pct(r["chg3"]) + ")",
        "🕯 ۱۲ ساعت اخیر (ساعتی): " + r["e1h"] + " | الگو: " + r["pattern"],
        "🧮 تکنیکال ساعتی: 🟢" + str(r["tp"]) + " 🔴" + str(r["tn"]) + " ⚪" + str(r["tz"]) + " | RSI " + format(r["rsi"], ".0f") + vr,
        "📺 TradingView → " + tvs,
        "📰 اخبار ۲۰ سایت: " + news_s,
        "🔮 ۳ ساعت آینده: " + verdict_s(r["total"]) + " (" + format(r["total"], "+.2f") + ")",
        "محدوده‌ی محتمل: " + price_s(r["lo"]) + " تا " + price_s(r["hi"]) + " | حمایت " + price_s(r["sup"]) + " | مقاومت " + price_s(r["res"]),
    ]
    return "\n".join(lines)


def market_trend(markets, glob, fg, btc_day):
    coins = [c for c in markets if is_real_coin(c)]
    ch24 = [pc(c, "24h") for c in coins if pc(c, "24h") is not None]
    ch1 = [pc(c, "1h") for c in coins if pc(c, "1h") is not None]
    up = sum(1 for x in ch24 if x > 0)
    med = float(np.median(ch24)) if ch24 else 0.0
    avg1 = float(np.mean(ch1)) if ch1 else 0.0
    gd = (glob or {}).get("data") or {}
    mcap_chg = gd.get("market_cap_change_percentage_24h_usd")
    mcap = (gd.get("total_market_cap") or {}).get("usd")
    vol = (gd.get("total_volume") or {}).get("usd")
    dom = gd.get("market_cap_percentage") or {}
    parts = []
    if ch24:
        parts.append(float(np.clip(med / 3, -1, 1)))
        parts.append((up / len(ch24) - 0.5) * 2)
    if mcap_chg is not None:
        parts.append(float(np.clip(mcap_chg / 3, -1, 1)))
    if btc_day is not None:
        parts.append(float(np.clip(btc_day / 3, -1, 1)))
    score = sum(parts) / len(parts) if parts else 0.0
    if score >= 0.25:
        label = "📈 صعودی"
    elif score <= -0.25:
        label = "📉 نزولی"
    else:
        label = "↔️ رنج / بی‌جهت"
    srt = sorted([c for c in coins if pc(c, "24h") is not None], key=lambda c: pc(c, "24h"))
    best = "، ".join((c["symbol"].upper() + " " + pct(pc(c, "24h"))) for c in srt[::-1][:3])
    worst = "، ".join((c["symbol"].upper() + " " + pct(pc(c, "24h"))) for c in srt[:3])
    L = ["🌍 روند امروز کل بازار کریپتو"]
    if mcap:
        L.append("ارزش کل بازار: " + money(mcap) + " (۲۴س: " + pct(mcap_chg) + ") | حجم ۲۴س: " + money(vol))
    if dom.get("btc"):
        L.append("دامیننس: BTC " + format(dom.get("btc"), ".1f") + "% | ETH " + format(dom.get("eth", 0), ".1f") + "%")
    if ch24:
        L.append("از " + str(len(ch24)) + " ارز برتر: 🟢" + str(up) + " صعودی، 🔴" + str(len(ch24) - up) +
                 " نزولی | میانه‌ی تغییر ۲۴س " + pct(med) + " | میانگین ۱ساعت اخیر " + pct(avg1))
    if btc_day is not None:
        L.append("کندل روزانه‌ی بیت‌کوین تا الان: " + ("🟩" if btc_day >= 0 else "🟥") + " " + pct(btc_day))
    if fg:
        L.append("😱 ترس و طمع: " + str(fg[0]) + " (" + str(fg[1]) + ") | دیروز " + str(fg[2]))
    fr = funding("BTC")
    if fr is not None:
        L.append("💸 فاندینگ BTC: " + format(fr, "+.4f") + "%")
    if best:
        L.append("🏆 بهترین‌ها: " + best)
        L.append("📉 بدترین‌ها: " + worst)
    L.append("\n📌 روند امروز: " + label + " (امتیاز " + format(score, "+.2f") + ")")
    return "\n".join(L), score


def make_grid_chart(items, path):
    items = [i for i in items if i.get("df") is not None]
    n = len(items)
    if not n:
        return False
    cols = 4
    nrows = (n + cols - 1) // cols
    fig, axes = plt.subplots(nrows, cols, figsize=(13, 3 * nrows), facecolor="#111")
    axes = np.array(axes).reshape(-1)
    for ax in axes:
        ax.set_facecolor("#111")
        ax.tick_params(colors="#888", labelsize=7)
        for s in ax.spines.values():
            s.set_color("#444")
    for ax, it in zip(axes, items):
        d = it["df"].tail(48).reset_index(drop=True)
        for i, r in d.iterrows():
            col = "#26a69a" if r.c >= r.o else "#ef5350"
            ax.vlines(i, r.l, r.h, color=col, linewidth=0.8)
            ax.bar(i, max(abs(r.c - r.o), r.h * 0.0003), bottom=min(r.o, r.c), color=col, width=0.7)
        e20 = ema(it["df"].c, 20).tail(48).values
        ax.plot(e20, color="#ffd54f", linewidth=1)
        t = it["total"]
        tag = "UP" if t >= 0.25 else "DOWN" if t <= -0.25 else "FLAT"
        ax.set_title(it["sym"] + "  1h  " + tag, color="white", fontsize=10)
        ax.set_xticks([])
    for ax in axes[n:]:
        ax.axis("off")
    fig.tight_layout()
    fig.savefig(path, dpi=100)
    plt.close(fig)
    return True


def _analysis_run():
    send("⏳ در حال تهیه‌ی تحلیل ۳ ساعته‌ی ۱۵ ارز برتر + FLOKI و روند بازار … (حدود ۲ تا ۳ دقیقه)")
    markets = get_markets(per_page=100)
    if not markets:
        send("⚠️ دریافت لیست ارزها از CoinGecko ناموفق بود (محدودیت درخواست). چند دقیقه بعد دوباره تلاش کنید.")
        return
    top = [c for c in markets if is_real_coin(c)][:ANALYSIS_TOP_N]
    have = {c["id"] for c in top}
    extra_ids = [i for i in ANALYSIS_EXTRA_IDS if i not in have]
    if extra_ids:
        top += get_markets(ids=extra_ids, per_page=len(extra_ids))
    st, glob = cg("/global")
    fg = fear_greed()
    btc_rows, _ = get_klines("BTC", "1d", 3, MAJOR_ORDER)
    btc_day = None
    if btc_rows:
        btc_day = (btc_rows[-1][4] / btc_rows[-1][1] - 1) * 100
    mtxt, mscore = market_trend(markets, glob if st == 200 else None, fg, btc_day)
    feeds, n_sites = analysis_feeds()

    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(lambda c: guarded_value(short_analysis, c, feeds, mscore), top))
    results = [r for r in results if r]

    now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    send("📊 تحلیل ۳ ساعته‌ی بازار کریپتو\n🕘 " + now + " (تهران)\n🌐 " + str(len(feeds)) + " از " + str(n_sites) +
             " سایت خبری/تحلیلی پاسخ دادند\n\n" + mtxt)
    try:
        if make_grid_chart(results, "/tmp/analysis_grid.png"):
            send_photo("/tmp/analysis_grid.png", "کندل‌استیک ساعتی (۴۸ ساعت اخیر) + EMA20")
    except Exception:
        traceback.print_exc()
    blocks = [fmt_short(r) for r in results]
    for i in range(0, len(blocks), 4):
        send("\n\n──────────\n\n".join(blocks[i:i + 4]))
    ups = [r["sym"] for r in results if r["ok"] and r["total"] >= 0.25]
    downs = [r["sym"] for r in results if r["ok"] and r["total"] <= -0.25]
    flat = [r["sym"] for r in results if r["ok"] and -0.25 < r["total"] < 0.25]
    send("📌 خلاصه‌ی ۳ ساعت آینده\n📈 صعودی: " + ("، ".join(ups) or "—") + "\n📉 نزولی: " + ("، ".join(downs) or "—") +
             "\n↔️ خنثی: " + ("، ".join(flat) or "—") +
             "\n\nℹ️ این تحلیل آماری است (کندل‌ها، اندیکاتورها، TradingView و اخبار ۲۰ سایت) و پیش‌بینی قطعی یا توصیه‌ی "
             "سرمایه‌گذاری نیست. ۲۰ سایت، سایت‌های خبری/تحلیلی رایگان هستند و نظر آن‌ها با کلمات کلیدی سنجیده می‌شود.")


def guarded_value(fn, *a):
    try:
        return fn(*a)
    except Exception:
        traceback.print_exc()
        return None


def analysis_now():
    if not _analysis_lock.acquire(blocking=False):
        send("⏳ یک تحلیل در حال انجام است؛ چند دقیقه صبر کنید.")
        return
    try:
        _analysis_run()
    finally:
        _analysis_lock.release()


# ===================== هشدار: افزودن اطلاعات ساعتی و دکمه‌ی بررسی =====================
def send(text):
    try:
        if text.startswith("🚨 هشدار حجم غیرعادی"):
            m = re.search(r"\(([^()\n]+)\)\n📉", text)
            mid = re.search(r"coingecko\.com/en/coins/([^\s]+)", text)
            if m:
                sym = m.group(1)
                key = re.sub(r"\W", "", sym).upper()
                if mid:
                    hint_ids[key] = mid.group(1)
                info = hourly_info.get(sym.upper())
                add = ""
                if info:
                    bn, bp, mult, ex = info
                    add = (f"⏳ خرید ۱ ساعت اخیر: {money(bn)} | ساعت قبل: {money(bp)} | "
                           f"{mult:.0f} برابر{'' if ex else ' (تخمینی)'}\n")
                text = text.replace("🔗 https", add + "🔗 https", 1)
                if key:
                    text += f"\n🔬 بررسی کامل پروژه و ارزندگی: /coin_{key}"
    except Exception:
        traceback.print_exc()
    return _raw_send(text)


# ===================== دستورها =====================
pool = ThreadPoolExecutor(max_workers=3)

HELP = ("✅ ربات فعال است\n"
        "/coin نام_یا_نماد ← بررسی کامل ارز (مثلاً /coin pepe)\n"
        "یا فقط نام ارز را بفرستید (مثلاً pepe)\n"
        "/analysis ← تحلیل ۳ ساعته‌ی ۱۵ ارز برتر + FLOKI و روند امروز بازار\n"
        "/news ← مهم‌ترین اخبار اقتصادی ۱۲ ساعت اخیر\n"
        "/report ← گزارش فوری BTC و ETH\n"
        "/status ← وضعیت ربات")


def guarded(fn, *a):
    try:
        fn(*a)
    except Exception:
        traceback.print_exc()
        send("⚠️ خطایی رخ داد؛ کمی بعد دوباره تلاش کنید.")


def poll_commands():
    offset = None
    r = tg("getUpdates", data={"offset": -1, "timeout": 0})
    try:
        if r and r.get("result"):
            offset = r["result"][-1]["update_id"] + 1
    except Exception:
        pass
    while True:
        try:
            r = tg("getUpdates", data={"offset": offset or 0, "timeout": 25})
            if not r or not r.get("ok"):
                time.sleep(5)
                continue
            for u in r["result"]:
                offset = u["update_id"] + 1
                m = u.get("message") or {}
                raw = (m.get("text") or "").strip()
                cid = str(m.get("chat", {}).get("id", ""))
                if not raw or not cid:
                    continue
                if CHAT_ID and cid != CHAT_ID:
                    continue
                if not state["chat_id"]:
                    state["chat_id"] = cid
                if raw.startswith("/"):
                    first, _, rest = raw.partition(" ")
                    first = first.split("@")[0]
                    cmd = first.lower()
                    rest = rest.strip()
                    if cmd in ("/start", "/help"):
                        send(HELP)
                    elif cmd == "/report":
                        report_flag.set()
                    elif cmd == "/status":
                        up = int((time.time() - state["started"]) / 60)
                        send(f"✅ ربات روشن است\n⏱ {up} دقیقه از شروع\n🔎 کوین‌های تاییدشده برای رصد: "
                                 f"{state['verified']}\n🚨 هشدارهای کوین ارسال‌شده: {state['alerts']}")
                    elif cmd == "/news":
                        pool.submit(guarded, news_now)
                    elif cmd in ("/analysis", "/tahlil"):
                        pool.submit(guarded, analysis_now)
                    elif cmd == "/coin":
                        if rest:
                            pool.submit(guarded, research, rest)
                        else:
                            send("نام یا نماد ارز را بنویسید. مثال: /coin pepe")
                    elif cmd.startswith("/coin_") and len(first) > 6:
                        pool.submit(guarded, research, first[6:])
                elif re.fullmatch(r"[A-Za-z0-9._\- ]{2,30}", raw):
                    pool.submit(guarded, research, raw)
        except Exception:
            traceback.print_exc()
            time.sleep(5)


if __name__ == "__main__":
    main()
