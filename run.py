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
