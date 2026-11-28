# -*- coding: utf-8 -*-
import os, time, threading, traceback, html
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


def send(text):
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
                text = (m.get("text") or "").strip().lower()
                cid = str(m.get("chat", {}).get("id", ""))
                if not text.startswith("/") or not cid:
                    continue
                if CHAT_ID and cid != CHAT_ID:
                    continue
                if not state["chat_id"]:
                    state["chat_id"] = cid
                    log("chat id ثبت شد:", cid)
                if text.startswith("/start"):
                    send("✅ ربات فعال است.\n/report ← گزارش فوری BTC و ETH\n/status ← وضعیت ربات")
                elif text.startswith("/report"):
                    report_flag.set()
                elif text.startswith("/status"):
                    up = int((time.time() - state["started"]) / 60)
                    send(f"✅ ربات روشن است\n⏱ {up} دقیقه از شروع\n🔎 کوین‌های تاییدشده برای رصد: {state['verified']}\n🚨 هشدارهای کوین ارسال‌شده: {state['alerts']}")
        except Exception:
            traceback.print_exc()
            time.sleep(5)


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


def check_coin(c):
    base = c["base"]
    rows, src = get_klines(base, "1m", WINDOW_MIN + 6)
    if not rows:
        return None
    closed = [r for r in rows if r[7]][-(WINDOW_MIN + 1):]
    if len(closed) < 5:
        return None
    best = None
    for i in range(1, len(closed)):
        prev, cur = closed[i - 1], closed[i]
        if (base, cur[0]) in seen_candles:
            continue
        pv, cv = prev[5], cur[5]
        if pv < MIN_PREV_VOL_USD or cv < pv * VOL_MULT:
            continue
        o, h, l, cl = cur[1], cur[2], cur[3], cur[4]
        if cl <= o:
            continue
        if cur[6] is not None:
            buy, exact = cur[6], True
        else:
            buy = cv * ((cl - l) / (h - l)) if h > l else 0
            exact = False
        if buy < MIN_BUY_USD or buy / cv < MIN_BUY_RATIO:
            continue
        pump = (cl - o) / o * 100
        if pump > MAX_CANDLE_PUMP_PCT:
            continue
        cand = {"ts": cur[0], "mult": cv / pv, "vol": cv, "prev": pv, "buy": buy, "exact": exact, "pump": pump, "price": cl}
        if best is None or cand["mult"] > best["mult"]:
            best = cand
    if best:
        best["src"] = src
    return best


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
    for fn in (poll_commands, verifier_loop, scanner_loop, btc_loop, pattern_loop, report_loop):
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


if __name__ == "__main__":
    main()
