"""
Gold radar: 15 news sources (fundamental) + 15 technical indicators.
If at least MIN_AGREE of each group agree on direction -> BUY/SELL signal
with leverage, entry, stop, targets and a chart image sent to Telegram.
"""
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
import numpy as np
import requests

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
STATE_FILE = "gold_state.json"
CHART_FILE = "gold_chart.png"
CARD_FILE = "gold_card.png"
GOLD = "#FFD700"

CFG = {
    "MIN_AGREE": 12,
    "RISK_PCT": 3.0,
    "MAX_LEVERAGE": 10,
    "ATR_STOP": 1.5,
    "COOLDOWN_H": 24,
    "DAILY_REPORT": True,
    "REPORT_HOUR_UTC": 7,
}

NEWS_SOURCES = [
    "reuters.com", "bloomberg.com", "cnbc.com", "marketwatch.com", "kitco.com",
    "fxstreet.com", "investing.com", "ft.com", "wsj.com", "forbes.com",
    "finance.yahoo.com", "barrons.com", "seekingalpha.com", "businessinsider.com", "gold.org",
]

BULL_WORDS = {"rise", "rises", "rising", "rose", "jump", "jumps", "jumped", "surge", "surges", "surged",
              "rally", "rallies", "rallied", "gain", "gains", "gained", "climb", "climbs", "climbed",
              "soar", "soars", "soared", "record", "higher", "up", "advance", "advances", "rebound",
              "rebounds", "bullish", "upside", "firm", "firmer", "strengthens", "extends"}
BEAR_WORDS = {"fall", "falls", "falling", "fell", "drop", "drops", "dropped", "slip", "slips", "slipped",
              "slide", "slides", "slid", "slump", "slumps", "plunge", "plunges", "plunged", "decline",
              "declines", "lower", "tumble", "tumbles", "retreat", "retreats", "dip", "dips", "down",
              "weaker", "bearish", "downside", "selloff", "pressure", "pressured", "loses", "lose"}
GOLD_WORDS = {"gold", "bullion", "xau", "xauusd"}


def send(text):
    if not TOKEN or not CHAT:
        print("Telegram not configured:\n", text)
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                      data={"chat_id": CHAT, "text": text, "disable_web_page_preview": "true"}, timeout=20)
    except Exception as e:
        print("send failed", e)


def send_photo(path, caption):
    if not TOKEN or not CHAT:
        print("photo saved:", path, caption)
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
    for i, (lab, val) in enumerate(rows):
        y = 0.58 - i * 0.085
        ax.text(0.09, y, lab, color="#E6C200", fontsize=20, fontweight="bold", ha="left", va="center")
        ax.text(0.91, y, val, color=GOLD, fontsize=22, fontweight="bold", ha="right", va="center")
    fig.savefig(path, facecolor=fig.get_facecolor())
    plt.close(fig)


def get_prices():
    headers = {"User-Agent": "Mozilla/5.0"}
    for sym in ("GC=F", "XAUUSD=X"):
        for host in ("query1", "query2"):
            try:
                r = requests.get(f"https://{host}.finance.yahoo.com/v8/finance/chart/{sym}",
                                 params={"range": "1y", "interval": "1d"}, headers=headers, timeout=20)
                if r.status_code != 200:
                    continue
                res = r.json()["chart"]["result"][0]
                q = res["indicators"]["quote"][0]
                rows = []
                for i, t in enumerate(res["timestamp"]):
                    o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
                    if None in (o, h, l, c):
                        continue
                    rows.append((t, o, h, l, c))
                if len(rows) > 120:
                    a = np.array(rows, dtype=float)
                    return {"t": a[:, 0], "o": a[:, 1], "h": a[:, 2], "l": a[:, 3], "c": a[:, 4], "sym": sym}
            except Exception as e:
                print("price error", sym, e)
            time.sleep(1)
    return None


def sma(x, n):
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        c = np.cumsum(np.insert(x, 0, 0.0))
        out[n - 1:] = (c[n:] - c[:-n]) / n
    return out


def ema(x, n):
    a = 2.0 / (n + 1)
    out = np.empty(len(x))
    out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def wilder(x, n):
    out = np.full(len(x), np.nan)
    valid = np.where(~np.isnan(x))[0]
    if len(valid) < n:
        return out
    f = valid[0]
    if len(x) - f < n:
        return out
    out[f + n - 1] = np.mean(x[f:f + n])
    for i in range(f + n, len(x)):
        out[i] = (out[i - 1] * (n - 1) + x[i]) / n
    return out


def rolling(x, n, fn):
    out = np.full(len(x), np.nan)
    for i in range(n - 1, len(x)):
        out[i] = fn(x[i - n + 1:i + 1])
    return out


def true_range(h, l, c):
    tr = np.empty(len(c))
    tr[0] = h[0] - l[0]
    for i in range(1, len(c)):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    return tr


def psar_bull(h, l, af0=0.02, afmax=0.2):
    n = len(h)
    ps = np.zeros(n)
    bull, af, ep = True, af0, h[0]
    ps[0] = l[0]
    for i in range(1, n):
        ps[i] = ps[i - 1] + af * (ep - ps[i - 1])
        if bull:
            ps[i] = min(ps[i], l[i - 1], l[i - 2] if i > 1 else l[i - 1])
            if l[i] < ps[i]:
                bull, ps[i], ep, af = False, ep, l[i], af0
            elif h[i] > ep:
                ep, af = h[i], min(af + af0, afmax)
        else:
            ps[i] = max(ps[i], h[i - 1], h[i - 2] if i > 1 else h[i - 1])
            if h[i] > ps[i]:
                bull, ps[i], ep, af = True, ep, h[i], af0
            elif l[i] < ep:
                ep, af = l[i], min(af + af0, afmax)
    return bull


def technical_votes(P):
    o, h, l, c = P["o"], P["h"], P["l"], P["c"]
    n = len(c)
    v = {}
    s20, s50, s200 = sma(c, 20), sma(c, 50), sma(c, 200)
    v["SMA20 vs SMA50"] = 1 if s20[-1] > s50[-1] else -1
    v["SMA50 vs SMA200"] = 1 if s50[-1] > s200[-1] else -1
    e21 = ema(c, 21)
    v["Price vs EMA21"] = 1 if c[-1] > e21[-1] else -1
    macd = ema(c, 12) - ema(c, 26)
    sig = ema(macd, 9)
    v["MACD vs signal"] = 1 if macd[-1] > sig[-1] else -1
    v["MACD vs zero"] = 1 if macd[-1] > 0 else -1

    d = np.diff(c)
    gain = wilder(np.where(d > 0, d, 0.0), 14)
    loss = wilder(np.where(d < 0, -d, 0.0), 14)
    rs = gain[-1] / loss[-1] if loss[-1] > 0 else 999
    rsi = 100 - 100 / (1 + rs)
    v["RSI 14"] = 1 if 50 < rsi < 70 else -1 if 30 < rsi < 50 else 0

    hh14 = rolling(h, 14, np.max)
    ll14 = rolling(l, 14, np.min)
    raw = 100 * (c - ll14) / np.where(hh14 - ll14 == 0, np.nan, hh14 - ll14)
    k = sma(np.nan_to_num(raw, nan=50.0), 3)
    dd = sma(np.nan_to_num(k, nan=50.0), 3)
    v["Stochastic"] = 1 if (k[-1] > dd[-1] and k[-1] < 85) else -1 if (k[-1] < dd[-1] and k[-1] > 15) else 0

    tp = (h + l + c) / 3
    tps = sma(tp, 20)
    mad = rolling(tp, 20, lambda w: np.mean(np.abs(w - np.mean(w))))
    cci = (tp[-1] - tps[-1]) / (0.015 * mad[-1]) if mad[-1] > 0 else 0
    v["CCI 20"] = 1 if cci > 0 else -1

    up = np.diff(h, prepend=h[0])
    dn = -np.diff(l, prepend=l[0])
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    atr14 = wilder(true_range(h, l, c), 14)
    pdi = 100 * wilder(pdm, 14) / atr14
    mdi = 100 * wilder(mdm, 14) / atr14
    dx = 100 * np.abs(pdi - mdi) / (pdi + mdi)
    adx = wilder(dx, 14)
    if adx[-1] > 20:
        v["ADX / DI"] = 1 if pdi[-1] > mdi[-1] else -1
    else:
        v["ADX / DI"] = 0

    hac = (o + h + l + c) / 4
    hao = np.empty(n)
    hao[0] = (o[0] + c[0]) / 2
    for i in range(1, n):
        hao[i] = (hao[i - 1] + hac[i - 1]) / 2
    v["Heikin-Ashi"] = 1 if (hac[-1] > hao[-1] and hac[-2] > hao[-2]) else -1 if (hac[-1] < hao[-1] and hac[-2] < hao[-2]) else 0

    wr = -100 * (hh14[-1] - c[-1]) / (hh14[-1] - ll14[-1]) if hh14[-1] > ll14[-1] else -50
    v["Williams %R"] = 1 if wr > -50 else -1
    v["Momentum 10"] = 1 if c[-1] > c[-11] else -1

    tenkan = (rolling(h, 9, np.max) + rolling(l, 9, np.min)) / 2
    kijun = (rolling(h, 26, np.max) + rolling(l, 26, np.min)) / 2
    span_a = (tenkan + kijun) / 2
    span_b = (rolling(h, 52, np.max) + rolling(l, 52, np.min)) / 2
    top = max(span_a[n - 27], span_b[n - 27])
    bot = min(span_a[n - 27], span_b[n - 27])
    v["Ichimoku cloud"] = 1 if c[-1] > top else -1 if c[-1] < bot else 0

    v["Parabolic SAR"] = 1 if psar_bull(h, l) else -1

    win_h, win_l = h[-26:], l[-26:]
    since_high = 25 - int(np.where(win_h == win_h.max())[0][-1])
    since_low = 25 - int(np.where(win_l == win_l.min())[0][-1])
    a_up, a_dn = 100 * (25 - since_high) / 25, 100 * (25 - since_low) / 25
    v["Aroon 25"] = 1 if a_up > a_dn else -1

    extra = {"atr": float(atr14[-1]), "ema21": float(e21[-1]), "rsi": float(rsi)}
    return v, extra


STOP_WORDS = {"as", "on", "after", "amid", "while", "with", "despite", "ahead", "but", "because",
              "before", "than", "if", "when", "from", "over", "and", "or", "though", "although"}


def headline_score(title):
    toks = re.findall(r"[a-z]+", title.lower())
    bull = bear = 0
    for i, t in enumerate(toks):
        if t not in GOLD_WORDS:
            continue
        for w in toks[i + 1: i + 6]:
            if w in STOP_WORDS:
                break
            bull += w in BULL_WORDS
            bear += w in BEAR_WORDS
    return 1 if bull > bear else -1 if bear > bull else 0


def source_vote(domain):
    try:
        r = requests.get("https://news.google.com/rss/search",
                         params={"q": f"gold price site:{domain} when:2d", "hl": "en-US", "gl": "US", "ceid": "US:en"},
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        if r.status_code != 200:
            return 0, 0
        root = ET.fromstring(r.content)
        titles = [it.findtext("title") or "" for it in root.iter("item")][:8]
    except Exception as e:
        print("news error", domain, e)
        return 0, 0
    net = sum(headline_score(t) for t in titles)
    vote = 1 if net >= 1 else -1 if net <= -1 else 0
    return vote, len(titles)


def fundamental_votes():
    votes = {}
    for dom in NEWS_SOURCES:
        votes[dom] = source_vote(dom)[0]
        time.sleep(1)
    return votes


def draw_chart(P, direction, plan, path):
    n = 90
    o, h, l, c = P["o"][-n:], P["h"][-n:], P["l"][-n:], P["c"][-n:]
    x = np.arange(n)
    fig, ax = plt.subplots(figsize=(11, 6.5), dpi=110)
    for i in range(n):
        col = "#1b9e5a" if c[i] >= o[i] else "#d6453d"
        ax.vlines(i, l[i], h[i], color=col, linewidth=1)
        ax.bar(i, abs(c[i] - o[i]) or 0.01, bottom=min(o[i], c[i]), color=col, width=0.7)
    allc = P["c"]
    ax.plot(x, sma(allc, 20)[-n:], color="#2a6fdb", linewidth=1.2, label="SMA20")
    ax.plot(x, sma(allc, 50)[-n:], color="#e08a00", linewidth=1.2, label="SMA50")
    ax.plot(x, ema(allc, 21)[-n:], color="#8e44ad", linewidth=1, linestyle="--", label="EMA21")

    ent, sl = plan["entry"], plan["sl"]
    ax.axhline(ent, color="#444", linewidth=1.3)
    ax.axhline(sl, color="#d6453d", linewidth=1.3)
    ax.axhspan(min(ent, sl), max(ent, sl), color="#d6453d", alpha=0.08)
    for name, val in (("TP1", plan["tp1"]), ("TP2", plan["tp2"]), ("TP3", plan["tp3"])):
        ax.axhline(val, color="#1b9e5a", linewidth=1.1, linestyle=":")
        ax.text(n + 0.5, val, f"{name} {val:,.1f}", color="#1b9e5a", va="center", fontsize=9,
                bbox=dict(facecolor="white", edgecolor="none", pad=1.5))
    ax.text(n + 0.5, ent, f"ENTRY {ent:,.1f}", color="#444", va="center", fontsize=9, fontweight="bold",
            bbox=dict(facecolor="white", edgecolor="none", pad=1.5))
    ax.text(n + 0.5, sl, f"SL {sl:,.1f}", color="#d6453d", va="center", fontsize=9, fontweight="bold",
            bbox=dict(facecolor="white", edgecolor="none", pad=1.5))
    ax.axhspan(min(ent, plan["tp3"]), max(ent, plan["tp3"]), color="#1b9e5a", alpha=0.06)

    dates = [datetime.fromtimestamp(t, timezone.utc).strftime("%d %b") for t in P["t"][-n:]]
    step = 10
    ax.set_xticks(x[::step])
    ax.set_xticklabels(dates[::step], fontsize=8)
    ax.set_xlim(-1, n + 14)
    ax.grid(alpha=0.25)
    ax.legend(loc="upper left", fontsize=8)
    ax.set_title(f"GOLD ({P['sym']}) daily - {direction} plan | leverage {plan['lev']}x", fontsize=12)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def make_plan(P, extra, direction):
    price = float(P["c"][-1])
    atr = extra["atr"]
    sgn = 1 if direction == "BUY" else -1
    stop_dist = CFG["ATR_STOP"] * atr
    stop_pct = stop_dist / price * 100
    lev = int(max(1, min(CFG["MAX_LEVERAGE"], round(CFG["RISK_PCT"] / stop_pct))))
    return {
        "entry": price,
        "sl": price - sgn * stop_dist,
        "tp1": price + sgn * stop_dist,
        "tp2": price + sgn * 2 * stop_dist,
        "tp3": price + sgn * 3 * stop_dist,
        "lev": lev,
        "stop_pct": stop_pct,
        "loss_margin": stop_pct * lev,
        "pullback": extra["ema21"],
    }


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(s):
    with open(STATE_FILE, "w") as f:
        json.dump(s, f)


def count(votes):
    vals = list(votes.values())
    return vals.count(1), vals.count(-1), vals.count(0)


def main():
    test = os.environ.get("TEST") == "1"
    now = time.time()
    state = load_state()

    P = get_prices()
    if P is None:
        print("no price data")
        if test:
            send("⚠️ قیمت طلا از Yahoo گرفته نشد. چند دقیقه بعد دوباره تست کن.")
        save_state(state)
        return

    tv, extra = technical_votes(P)
    fv = fundamental_votes()
    tb, tbear, tn = count(tv)
    fb, fbear, fn = count(fv)
    price = float(P["c"][-1])
    need = CFG["MIN_AGREE"]
    print(f"tech {tb}/{tbear}/{tn}  fund {fb}/{fbear}/{fn}")

    direction = None
    if fb >= need and tb >= need:
        direction = "BUY"
    elif fbear >= need and tbear >= need:
        direction = "SELL"

    summary = (f"قیمت طلا: ${price:,.1f}\n"
               f"📰 اقتصادی (۱۵ منبع): {fb} صعودی | {fbear} نزولی | {fn} بدون نظر\n"
               f"📈 تکنیکال (۱۵ اندیکاتور): {tb} صعودی | {tbear} نزولی | {tn} خنثی")

    if test:
        lead = "BUY" if tb >= tbear else "SELL"
        plan = make_plan(P, extra, lead)
        draw_chart(P, lead, plan, CHART_FILE)
        send("✅ تست رادار طلا\n" + summary +
             f"\n\nشرط سیگنال: حداقل {need} از ۱۵ در هر دو گروه هم‌عقیده باشن.\n"
             "عکس زیر فقط نمونه‌ی ظاهر نمودار است و سیگنال واقعی نیست.")
        make_card(CARD_FILE, "GOLD TEST", "gold alert card sample",
                  [("Price", f"{price:,.1f}"), ("Leverage", f"{plan['lev']}x"),
                   ("Entry", f"{plan['entry']:,.1f}"), ("Stop Loss", f"{plan['sl']:,.1f}"),
                   ("TP1", f"{plan['tp1']:,.1f}"), ("TP3", f"{plan['tp3']:,.1f}")])
        send_photo(CARD_FILE, "نمونه کارت آلارم (رنگ طلایی)")
        send_photo(CHART_FILE, f"نمونه نمودار ({lead})")

    if direction:
        last = state.get("last", {})
        if not (last.get("dir") == direction and now - last.get("t", 0) < CFG["COOLDOWN_H"] * 3600):
            plan = make_plan(P, extra, direction)
            draw_chart(P, direction, plan, CHART_FILE)
            fa = "صعودی 🟢 (خرید / Long)" if direction == "BUY" else "نزولی 🔴 (فروش / Short)"
            msg = (
                f"🥇 سیگنال طلا: {fa}\n\n{summary}\n\n"
                f"اهرم پیشنهادی: {plan['lev']}x (سقف {CFG['MAX_LEVERAGE']}x)\n"
                f"نقطه ورود: {plan['entry']:,.1f}\n"
                f"ورود محتاطانه‌تر (برگشت تا EMA21): {plan['pullback']:,.1f}\n"
                f"حدضرر: {plan['sl']:,.1f} ({plan['stop_pct']:.2f}٪ فاصله)\n"
                f"هدف ۱: {plan['tp1']:,.1f}\nهدف ۲: {plan['tp2']:,.1f}\nهدف ۳: {plan['tp3']:,.1f}\n\n"
                f"اگه حدضرر بخوره با اهرم {plan['lev']}x حدود {plan['loss_margin']:.1f}٪ از سرمایه‌ی همین معامله از دست می‌ره.\n"
                "⚠️ این تحلیل خودکار و تضمین سود نیست؛ حتماً حدضرر بذار و بیش از توان ریسک‌پذیری‌ات وارد نشو."
            )
            make_card(CARD_FILE, "GOLD SIGNAL",
                      "▲ BUY / LONG" if direction == "BUY" else "▼ SELL / SHORT",
                      [("Leverage", f"{plan['lev']}x"), ("Entry", f"{plan['entry']:,.1f}"),
                       ("Stop Loss", f"{plan['sl']:,.1f}"), ("TP1", f"{plan['tp1']:,.1f}"),
                       ("TP2", f"{plan['tp2']:,.1f}"), ("TP3", f"{plan['tp3']:,.1f}")])
            if not send_photo(CARD_FILE, msg):
                send(msg)
            send_photo(CHART_FILE, f"GOLD {direction} | Entry {plan['entry']:,.1f} | SL {plan['sl']:,.1f}")
            state["last"] = {"dir": direction, "t": now}
    elif CFG["DAILY_REPORT"] and not test:
        utc = datetime.now(timezone.utc)
        day = utc.strftime("%Y-%m-%d")
        if utc.hour >= CFG["REPORT_HOUR_UTC"] and state.get("report_day") != day:
            send("📊 گزارش روزانه طلا (سیگنالی نیست)\n" + summary +
                 f"\nبرای سیگنال باید حداقل {need} نفر در هر دو گروه هم‌نظر باشن.")
            state["report_day"] = day

    save_state(state)


if __name__ == "__main__":
    main()
