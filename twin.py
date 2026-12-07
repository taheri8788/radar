# -*- coding: utf-8 -*-
"""
twin.py : هشدار دوقلوی کف و سقف (Tweezer) روی کندل ۵ دقیقه، ۱۵ دقیقه، ۱ ساعته، ۴ ساعته و روزانه
برای ارزهای فهرست TW_COINS. هر هشدار پوزیشن، ورود، حد ضرر، اهداف و اندازه‌ی معامله دارد
و اگر با /levels خوشه ثبت کرده باشید، پلن با خوشه‌ها اصلاح می‌شود.
دستور /tw : نشان می‌دهد الان روی هر تایم‌فریم الگو چقدر به کامل شدن نزدیک است و چرا هشدار نیامده.
"""
import re, threading, time, traceback
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

TW_COINS = ["BTC", "ETH", "SOL", "XRP"]                       # برای اضافه کردن ارز، اسمش را به این لیست اضافه کنید
TW_TFS = ["5m", "15m", "1h", "4h", "1d"]
TW_TF_MS = {"5m": 300000, "15m": 900000, "1h": 3600000, "4h": 14400000, "1d": 86400000}
TW_TF_FA = {"5m": "۵ دقیقه", "15m": "۱۵ دقیقه", "1h": "۱ ساعته", "4h": "۴ ساعته", "1d": "روزانه"}
TW_BASE_SCORE = {"5m": 1, "15m": 1, "1h": 2, "4h": 3, "1d": 3}
TW_OKX = {"5m": "5m", "15m": "15m", "1h": "1H", "4h": "4H", "1d": "1D"}
TW_KU = {"5m": "5min", "15m": "15min", "1h": "1hour", "4h": "4hour", "1d": "1day"}
TW_BN = {"5m": "5m", "15m": "15m", "1h": "1h", "4h": "4h", "1d": "1d"}
TW_MX = {"5m": "5m", "15m": "15m", "1h": "60m", "4h": "4h", "1d": "1d"}
TW_POOL = ThreadPoolExecutor(max_workers=2)
TW_LAST = {}          # (نماد، تایم‌فریم) -> زمان باز شدن آخرین کندل بررسی‌شده
TW_SENT = {}          # (نماد، تایم‌فریم، جهت) -> زمان آخرین هشدار
TW_MODS = {}


# ===================== دریافت کندل از چند صرافی =====================
def tw_one(name, sym, tf, limit):
    if name == "okx":
        st, d = http_json("https://www.okx.com/api/v5/market/candles",
                          {"instId": sym + "-USDT", "bar": TW_OKX[tf], "limit": min(limit, 300)})
        if st in (403, 429):
            src_down["okx"] = time.time() + 600
        if st == 200 and d and d.get("code") == "0" and d.get("data"):
            rows = [[int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[7]), None] for x in d["data"]]
            rows.sort(key=lambda r: r[0])
            return rows
    elif name == "kucoin":
        start = int(time.time() - limit * TW_TF_MS[tf] / 1000)
        st, d = http_json("https://api.kucoin.com/api/v1/market/candles",
                          {"symbol": sym + "-USDT", "type": TW_KU[tf], "startAt": start})
        if st in (403, 429):
            src_down["kucoin"] = time.time() + 600
        if st == 200 and d and d.get("data"):
            rows = [[int(x[0]) * 1000, float(x[1]), float(x[3]), float(x[4]), float(x[2]), float(x[6]), None] for x in d["data"]]
            rows.sort(key=lambda r: r[0])
            return rows[-limit:]
    elif name == "binance":
        for host in ("https://data-api.binance.vision", "https://api.binance.com"):
            st, d = http_json(host + "/api/v3/klines", {"symbol": sym + "USDT", "interval": TW_BN[tf], "limit": limit})
            if st in (451, 403, 418, 429):
                src_down["binance"] = time.time() + 900
                continue
            if st == 200 and isinstance(d, list) and d:
                return [[int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[7]), None] for x in d]
            if st == 400:
                return None
    elif name == "mexc":
        st, d = http_json("https://api.mexc.com/api/v3/klines", {"symbol": sym + "USDT", "interval": TW_MX[tf], "limit": limit})
        if st in (403, 429):
            src_down["mexc"] = time.time() + 600
        if st == 200 and isinstance(d, list) and d:
            return [[int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[7]), None] for x in d]
    return None


def tw_fetch(sym, tf, limit=120):
    ms = TW_TF_MS[tf]
    now = int(time.time() * 1000)
    for name in ("okx", "kucoin", "binance", "mexc"):
        if src_down.get(name, 0) > time.time():
            continue
        try:
            rows = tw_one(name, sym, tf, limit)
        except Exception:
            rows = None
        if rows:
            df = pd.DataFrame([r[:6] for r in rows if r[0] + ms <= now], columns=["t", "o", "h", "l", "c", "v"])
            last_price = float(rows[-1][4])
            if len(df) >= 30:
                return df, last_price
    return None, None

# ===================== ساخت پیام و پلن =====================
def tw_build(sym, tf, kind, df):
    a, b = df.iloc[-2], df.iloc[-1]
    at = float(atr(df).iloc[-1])
    if not at or np.isnan(at) or at <= 0:
        at = float((df.h - df.l).tail(14).mean())
    price = float(b.c)
    long = kind == "bottom"
    if long:
        common = float(min(a.l, b.l))
        entry = price
        stop = min(common - 0.3 * at, entry - 0.6 * at)
        R = entry - stop
        t1, t2 = entry + 1.5 * R, entry + 2.5 * R
    else:
        common = float(max(a.h, b.h))
        entry = price
        stop = max(common + 0.3 * at, entry + 0.6 * at)
        R = stop - entry
        t1, t2 = entry - 1.5 * R, entry - 2.5 * R
    vol_ok = bool(b.v >= 1.3 * float(df.v.iloc[-22:-2].mean()))
    score = TW_BASE_SCORE[tf] + (1 if vol_ok else 0)
    grade = "A" if score >= 4 else "B" if score == 3 else "C"
    risk_pct = R / entry * 100 if entry else 0
    sig = {"dir": "long" if long else "short", "price": price, "entry": entry, "stop": stop, "t1": t1, "t2": t2,
           "grade": grade, "risk_pct": risk_pct, "size_pct": min(100.0, 100.0 / risk_pct) if risk_pct > 0 else 0}
    lv_lines, notes = [], []
    lv = TW_MODS.get("levels")
    if lv is not None:
        try:
            levels, age, expired = lv.lv_get(sym)
            if expired:
                lv_lines = lv.lv_lines_for(sym, price)
            elif levels:
                lv_lines = lv.lv_section_lines(sym, price, levels, age)
                notes = lv.lv_adjust(sig, at, levels)
        except Exception:
            traceback.print_exc()
    close_t = datetime.fromtimestamp((int(df.t.iloc[-1]) + TW_TF_MS[tf]) / 1000, TZ).strftime("%H:%M")
    L = []
    L.append("🕯 " + ("دوقلوی کف (Tweezer Bottom)" if long else "دوقلوی سقف (Tweezer Top)") + " — " + sym + " | " +
             TW_TF_FA[tf])
    L.append(("🟥🟩" if long else "🟩🟥") + " دو کندل آخر (بسته‌شده ساعت " + close_t + " تهران)")
    L.append(("⬇️ کف مشترک: " if long else "⬆️ سقف مشترک: ") + price_s(common) + " (" +
             (price_s(float(a.l)) + " و " + price_s(float(b.l)) if long else price_s(float(a.h)) + " و " + price_s(float(b.h))) + ")")
    L.append("💵 قیمت الان: " + price_s(price))
    L.append("🏅 درجه‌ی اعتماد: " + sig["grade"] + (" (تایم‌فریم کوتاه نویز زیاد دارد)" if tf in ("5m", "15m") else "") +
             (" | حجم کندل دوم بالاتر از معمول است" if vol_ok else ""))
    L.append("")
    L.append("یعنی چه؟ " + ("دو کندل پشت‌سرهم به یک کف رسیدند و برگشتند؛ احتمال برگشت صعودی هست."
                          if long else "دو کندل پشت‌سرهم به یک سقف رسیدند و برگشتند؛ احتمال برگشت نزولی هست."))
    L.append(("📈 پوزیشن پیشنهادی: خرید (Long)" if long else "📉 پوزیشن پیشنهادی: فروش (Short)"))
    if not long:
        L.append("(اگر معامله‌ی آتی/مارجین ندارید، یعنی وارد خرید نشوید یا بخشی از دارایی را بفروشید.)")
    L.append("📍 ورود: حدود " + price_s(sig["entry"]) + " (بعد از بسته‌شدن کندل تأیید)")
    L.append("🛑 حد ضرر: " + ("زیر " if long else "بالای ") + price_s(sig["stop"]) + " (ریسک ≈ " + format(sig["risk_pct"], ".2f") + "٪)")
    L.append("🎯 هدف ۱: " + price_s(sig["t1"]) + " | هدف ۲: " + price_s(sig["t2"]))
    L.append("💰 اندازه‌ی معامله با ریسک ۱٪ سرمایه ≈ " + format(sig["size_pct"], ".0f") + "٪ سرمایه (بدون اهرم)")
    L.append("⏱ اعتبار حدود ۶ کندل بعدی همین تایم‌فریم است. اگر قبلش به هدف ۱ رسید، دنبالش نکنید.")
    if lv_lines or notes:
        L.append("")
        L += lv_lines
        if notes:
            L.append("🔧 پلن با خوشه‌ها اصلاح شد:")
            L += ["  • " + n for n in notes]
    L.append("\n⚠️ الگو تضمین نیست؛ بهتر است با کندل بعدی تأیید شود. توصیه‌ی مالی نیست.")
    return "\n".join(L), sig


def tw_diag(df):
    a, b = df.iloc[-2], df.iloc[-1]
    at = float(atr(df).iloc[-1])
    if not at or np.isnan(at) or at <= 0:
        return "ATR نامشخص"
    prior = df.iloc[-12:-2]
    red_a, green_a = a.c < a.o, a.c > a.o
    red_b, green_b = b.c < b.o, b.c > b.o
    if red_a and green_b:
        miss = []
        d = abs(a.l - b.l) / at
        if d > 0.15:
            miss.append("اختلاف دو کف " + format(d, ".2f") + " برابر ATR است (باید ≤ ۰٫۱۵ باشد)")
        if min(a.l, b.l) > prior.l.min():
            miss.append("کف مشترک پایین‌ترین کف ۱۰ کندل قبل نیست")
        if not (df.c.iloc[-3] < df.c.iloc[-8]):
            miss.append("قبل از آن ریزش مشخصی نبوده")
        return "✅ دوقلوی کف کامل است" if not miss else "⚠️ نزدیک به دوقلوی کف، ولی: " + "؛ ".join(miss)
    if green_a and red_b:
        miss = []
        d = abs(a.h - b.h) / at
        if d > 0.15:
            miss.append("اختلاف دو سقف " + format(d, ".2f") + " برابر ATR است (باید ≤ ۰٫۱۵ باشد)")
        if max(a.h, b.h) < prior.h.max():
            miss.append("سقف مشترک بالاترین سقف ۱۰ کندل قبل نیست")
        if not (df.c.iloc[-3] > df.c.iloc[-8]):
            miss.append("قبل از آن صعود مشخصی نبوده")
        return "✅ دوقلوی سقف کامل است" if not miss else "⚠️ نزدیک به دوقلوی سقف، ولی: " + "؛ ".join(miss)
    col = lambda c: "سبز" if c.c > c.o else "قرمز" if c.c < c.o else "بدون بدنه"
    return "❌ رنگ دو کندل آخر مناسب نیست (" + col(a) + "، " + col(b) + ")"


# ===================== حلقه‌ی اصلی =====================
def tw_check(sym, tf, now_ms=None):
    """یک بار بررسی؛ اگر الگوی تازه باشد متن پیام را برمی‌گرداند."""
    now_ms = now_ms or int(time.time() * 1000)
    ms = TW_TF_MS[tf]
    open_ts = (now_ms // ms) * ms - ms
    age = now_ms - (open_ts + ms)
    if age < 4000:
        return None
    key = (sym, tf)
    if TW_LAST.get(key) == open_ts:
        return None
    df, _ = tw_fetch(sym, tf, 120)
    if df is None:
        if age > 180000:
            TW_LAST[key] = open_ts
        return None
    if int(df.t.iloc[-1]) != open_ts:
        if age > 180000:
            TW_LAST[key] = open_ts      # صرافی کندل را نداد؛ منتظر نمان
        return None
    TW_LAST[key] = open_ts
    if age > 8 * 60 * 1000:
        return None                     # الگوی قدیمی (مثلاً بعد از ری‌استارت)
    kind = tweezer(df)
    if not kind:
        return None
    d = "long" if kind == "bottom" else "short"
    last = TW_SENT.get((sym, tf, d), 0)
    if time.time() - last < 3 * ms / 1000.0:
        return None
    TW_SENT[(sym, tf, d)] = time.time()
    text, sig = tw_build(sym, tf, kind, df)
    return text


def tw_loop():
    time.sleep(45)
    while True:
        try:
            for sym in TW_COINS:
                for tf in TW_TFS:
                    try:
                        text = tw_check(sym, tf)
                        if text:
                            send(text)
                    except Exception:
                        traceback.print_exc()
        except Exception:
            traceback.print_exc()
        time.sleep(20)


# ===================== دستور /tw =====================
def tw_status():
    send("⏳ در حال بررسی دوقلوی کف/سقف روی همه‌ی تایم‌فریم‌ها …")
    L = ["🔎 وضعیت دوقلوی کف/سقف (آخرین دو کندل بسته‌شده)"]
    for sym in TW_COINS:
        L.append("\n" + sym)
        for tf in TW_TFS:
            try:
                df, _ = tw_fetch(sym, tf, 120)
                L.append("• " + TW_TF_FA[tf] + ": " + (tw_diag(df) if df is not None else "داده‌ی کندل دریافت نشد"))
            except Exception:
                L.append("• " + TW_TF_FA[tf] + ": خطا")
    L.append("\nℹ️ فقط وقتی «✅ کامل» شود و کندل دوم تازه بسته شده باشد، هشدار می‌آید.")
    send("\n".join(L))


def tw_handle_update(u):
    m = u.get("message") or {}
    low = (m.get("text") or "").strip().lower().split("@")[0]
    if low != "/tw":
        return
    cid = str(m.get("chat", {}).get("id", ""))
    allowed = CHAT_ID or str((state or {}).get("chat_id") or "")
    if allowed and cid != str(allowed):
        return
    if time.time() - m.get("date", 0) > 180:
        return
    TW_POOL.submit(guarded, tw_status)


def install(g):
    g["PATTERN_TFS"] = []        # هشدار قدیمی دوقلو غیرفعال می‌شود تا پیام تکراری نیاید
    try:
        import levels
        TW_MODS["levels"] = levels
    except Exception:
        traceback.print_exc()
    try:
        import extra
        extra.PP_COMMANDS[:0] = [("tw", "وضعیت دوقلوی کف/سقف همه‌ی تایم‌فریم‌ها")]
    except Exception:
        traceback.print_exc()
    tg0 = g["tg"]

    def tg_tw(method, **kw):
        r = tg0(method, **kw)
        if method == "getUpdates":
            try:
                if r and r.get("ok"):
                    for u in r.get("result", []):
                        tw_handle_update(u)
            except Exception:
                traceback.print_exc()
        return r

    g["tg"] = tg_tw
    globals().update({k: v for k, v in g.items() if not k.startswith("__") and not k.startswith("tw_")})
    threading.Thread(target=tw_loop, daemon=True).start()
    g["log"]("افزونه‌ی دوقلوی کف/سقف فعال شد: " + "، ".join(TW_COINS) + " روی " + "، ".join(TW_TFS))
