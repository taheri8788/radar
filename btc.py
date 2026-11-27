"""
Bitcoin 1-minute candle alert (option B: long-running watcher).
Alerts when a single 1-minute candle's range (lowest -> highest price) >= THRESHOLD_USD.
Polls Coinbase (fallback Kraken, Bitstamp) every few seconds for ~55 minutes per run.
"""
import json
import os
import time
from datetime import datetime, timedelta, timezone

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
import requests

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
STATE_FILE = "btc_state.json"
CARD_FILE = "btc_card.png"
START = time.time()

CFG = {
    "THRESHOLD_USD": 1500,
    "POLL_SECONDS": 5,
    "RUN_MINUTES": float(os.environ.get("RUN_MINUTES") or 55),
    "LOOKBACK_MIN": 20,
    "DAILY_REPORT": True,
    "REPORT_HOUR_UTC": 7,
}

GOLD = "#FFD700"
HDR = {"User-Agent": "Mozilla/5.0 (radar-bot)"}


def send_text(text):
    if not TOKEN or not CHAT:
        print("Telegram not configured:\n", text)
        return True
    try:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                          data={"chat_id": CHAT, "text": text}, timeout=20)
        return r.ok
    except Exception as e:
        print("send failed", e)
        return False


def send_photo(path, caption):
    if not TOKEN or not CHAT:
        print("photo:", path, caption)
        return True
    try:
        with open(path, "rb") as f:
            r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendPhoto",
                              data={"chat_id": CHAT, "caption": caption[:1000]},
                              files={"photo": f}, timeout=60)
        return r.ok
    except Exception as e:
        print("photo failed", e)
        return False


def make_card(path, title, subtitle, rows):
    fig = plt.figure(figsize=(8, 5.2), dpi=120, facecolor="#0b0b0b")
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")
    ax.add_patch(Rectangle((0.02, 0.03), 0.96, 0.94, fill=False, edgecolor=GOLD, linewidth=3))
    ax.text(0.5, 0.86, title, color=GOLD, fontsize=34, fontweight="bold", ha="center", va="center")
    ax.text(0.5, 0.74, subtitle, color="#FFE680", fontsize=20, fontweight="bold", ha="center", va="center")
    ax.plot([0.08, 0.92], [0.67, 0.67], color=GOLD, linewidth=1.5)
    top, bottom = 0.58, 0.10
    step = (top - bottom) / max(len(rows) - 1, 1) if len(rows) > 1 else 0
    for i, (lab, val) in enumerate(rows):
        y = top - i * min(step, 0.1)
        ax.text(0.09, y, lab, color="#E6C200", fontsize=21, fontweight="bold", ha="left", va="center")
        ax.text(0.91, y, val, color=GOLD, fontsize=23, fontweight="bold", ha="right", va="center")
    fig.savefig(path, facecolor=fig.get_facecolor())
    plt.close(fig)


def fetch_coinbase():
    r = requests.get("https://api.exchange.coinbase.com/products/BTC-USD/candles",
                     params={"granularity": 60}, headers=HDR, timeout=10)
    if r.status_code != 200:
        return None
    return [{"t": int(x[0]), "l": float(x[1]), "h": float(x[2]), "o": float(x[3]), "c": float(x[4])}
            for x in r.json()[:40]]


def fetch_kraken():
    r = requests.get("https://api.kraken.com/0/public/OHLC",
                     params={"pair": "XBTUSD", "interval": 1}, headers=HDR, timeout=10)
    if r.status_code != 200:
        return None
    res = r.json().get("result", {})
    key = [k for k in res if k != "last"][0]
    return [{"t": int(x[0]), "o": float(x[1]), "h": float(x[2]), "l": float(x[3]), "c": float(x[4])}
            for x in res[key][-40:]][::-1]


def fetch_bitstamp():
    r = requests.get("https://www.bitstamp.net/api/v2/ohlc/btcusd/",
                     params={"step": 60, "limit": 40}, headers=HDR, timeout=10)
    if r.status_code != 200:
        return None
    rows = r.json()["data"]["ohlc"]
    return [{"t": int(x["timestamp"]), "o": float(x["open"]), "h": float(x["high"]),
             "l": float(x["low"]), "c": float(x["close"])} for x in rows][::-1]


SOURCES = [("Coinbase", fetch_coinbase), ("Kraken", fetch_kraken), ("Bitstamp", fetch_bitstamp)]


def fetch_candles():
    for name, fn in SOURCES:
        try:
            c = fn()
            if c:
                return c, name
        except Exception as e:
            print("fetch error", name, e)
    return None, None


def load_state():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("alerted", {})
    return s


def save_state(s):
    cutoff = time.time() - 6 * 3600
    s["alerted"] = {k: v for k, v in s["alerted"].items() if v > cutoff}
    with open(STATE_FILE, "w") as f:
        json.dump(s, f)


def fa_time(ts):
    utc = datetime.fromtimestamp(ts, timezone.utc)
    ir = utc + timedelta(hours=3, minutes=30)
    return utc.strftime("%H:%M"), ir.strftime("%H:%M")


def alert(candle, source, state):
    rng = candle["h"] - candle["l"]
    up = candle["c"] >= candle["o"]
    utc_t, ir_t = fa_time(candle["t"])
    forming = time.time() - candle["t"] < 60
    arrow = "▲" if up else "▼"
    make_card(CARD_FILE, f"BTC {arrow} {rng:,.0f} USD", "move inside ONE 1-minute candle",
              [("High", f"{candle['h']:,.1f}"), ("Low", f"{candle['l']:,.1f}"),
               ("Open", f"{candle['o']:,.1f}"), ("Close", f"{candle['c']:,.1f}"),
               ("Time UTC", utc_t)])
    cap = (f"🚨 هشدار بیت‌کوین: حرکت {rng:,.0f} دلاری در یک کندل ۱ دقیقه‌ای\n"
           f"جهت کندل: {'صعودی 🟢' if up else 'نزولی 🔴'}\n"
           f"بالاترین: {candle['h']:,.1f} | پایین‌ترین: {candle['l']:,.1f}\n"
           f"باز: {candle['o']:,.1f} | بسته: {candle['c']:,.1f}\n"
           f"ساعت کندل: {ir_t} (ایران) | {utc_t} (UTC)\n"
           f"منبع: {source} (BTC-USD)\n"
           + ("⏳ این کندل هنوز بسته نشده و ممکنه بیشتر هم بشه.\n" if forming else "") +
           "⚠️ قبل از هر معامله خودت بررسی کن.")
    if not send_photo(CARD_FILE, cap):
        send_text(cap)
    state["alerted"][str(candle["t"])] = time.time()
    save_state(state)


def check(candles, source, state):
    now = time.time()
    n = 0
    for c in candles:
        if now - c["t"] > CFG["LOOKBACK_MIN"] * 60 + 60:
            continue
        if c["h"] - c["l"] >= CFG["THRESHOLD_USD"] and str(c["t"]) not in state["alerted"]:
            alert(c, source, state)
            n += 1
    return n


def main():
    test = os.environ.get("TEST") == "1"
    state = load_state()

    if test:
        candles, src = fetch_candles()
        if not candles:
            send_text("⚠️ قیمت بیت‌کوین از کوین‌بیس، کراکن و بیت‌استمپ گرفته نشد. چند دقیقه بعد دوباره تست کن.")
            return
        last = candles[0]
        biggest = max(c["h"] - c["l"] for c in candles)
        make_card(CARD_FILE, "BTC TEST", "gold alert card sample",
                  [("Price", f"{last['c']:,.1f}"), ("Last 1m range", f"{last['h'] - last['l']:,.1f}"),
                   ("Biggest (40m)", f"{biggest:,.1f}"), ("Trigger", f"{CFG['THRESHOLD_USD']:,} USD")])
        send_photo(CARD_FILE, f"✅ تست رادار بیت‌کوین\nقیمت: {last['c']:,.1f}\n"
                              f"بزرگ‌ترین کندل ۱ دقیقه‌ای ۴۰ دقیقه اخیر: {biggest:,.1f} دلار\n"
                              f"آلارم وقتی میاد که یک کندل ۱ دقیقه‌ای حداقل {CFG['THRESHOLD_USD']:,} دلار فاصله‌ی بالاترین تا پایین‌ترین قیمت داشته باشه.\n"
                              f"منبع: {src}")
        return

    deadline = START + CFG["RUN_MINUTES"] * 60
    fails = 0
    warned = False
    print("watching...")
    while time.time() < deadline:
        candles, src = fetch_candles()
        if candles:
            fails = 0
            check(candles, src, state)
            if CFG["DAILY_REPORT"]:
                utc = datetime.now(timezone.utc)
                day = utc.strftime("%Y-%m-%d")
                if utc.hour >= CFG["REPORT_HOUR_UTC"] and state.get("report_day") != day:
                    biggest = max(c["h"] - c["l"] for c in candles)
                    send_text(f"📊 رادار بیت‌کوین فعاله\nقیمت: {candles[0]['c']:,.1f}\n"
                              f"بزرگ‌ترین کندل ۱ دقیقه‌ای ۴۰ دقیقه اخیر: {biggest:,.1f} دلار\n"
                              f"حد آلارم: {CFG['THRESHOLD_USD']:,} دلار")
                    state["report_day"] = day
                    save_state(state)
        else:
            fails += 1
            if fails * CFG["POLL_SECONDS"] >= 300 and not warned:
                send_text("⚠️ بیشتر از ۵ دقیقه‌ست قیمت بیت‌کوین از هیچ صرافی گرفته نمی‌شه.")
                warned = True
        time.sleep(CFG["POLL_SECONDS"])
    save_state(state)


if __name__ == "__main__":
    main()
