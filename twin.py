# -*- coding: utf-8 -*-
"""
twin.py : هشدار دوقلوی کف و سقف (Tweezer) روی کندل ۵ دقیقه، ۱۵ دقیقه، ۱ ساعته، ۴ ساعته و روزانه
برای ارزهای فهرست TW_COINS. هر هشدار پوزیشن، ورود، حد ضرر، اهداف و اندازه‌ی معامله دارد
و اگر با /levels خوشه ثبت کرده باشید، پلن با خوشه‌ها اصلاح می‌شود.

شرط‌های سخت‌گیرانه (برای کم شدن پیام‌ها):
۱) اندازه‌ی هر دو کندل دوقلو (از بالاترین تا پایین‌ترین نقطه، با سایه) حداقل ۳ برابر کندلِ قبل از آن‌ها باشد.
۲) هر یک از ۳ کندل قبلی (هم بدنه و هم سایه) حداکثر نصف هر کندل دوقلو را بپوشاند.
۳) کف/سقف مشترک تقریباً برابر باشد و پایین‌ترین/بالاترین نقطه‌ی ۳۰ کندل قبل باشد.
۴) کندل‌ها نسبت به ATR بزرگ باشند (نه کندل ریز).
۵) روی ۵ و ۱۵ دقیقه فقط درجه‌ی B یا بالاتر ارسال می‌شود؛ زمان انتظار (cooldown) و سقف ساعتی هم دارد.
دستور /tw : نشان می‌دهد الان روی هر تایم‌فریم کدام شرط‌ها رد شده‌اند.
"""
import re, threading, time, traceback
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

TW_COINS = ["BTC", "ETH"]                       # برای اضافه کردن ارز، اسمش را به این لیست اضافه کنید
TW_TFS = ["5m", "15m", "1h", "4h", "1d"]
TW_TF_MS = {"5m": 300000, "15m": 900000, "1h": 3600000, "4h": 14400000, "1d": 86400000}
TW_TF_FA = {"5m": "۵ دقیقه", "15m": "۱۵ دقیقه", "1h": "۱ ساعته", "4h": "۴ ساعته", "1d": "روزانه"}
TW_BASE_SCORE = {"5m": 1, "15m": 1, "1h": 2, "4h": 3, "1d": 3}
TW_RANK = {"A": 3, "B": 2, "C": 1}
TW_MIN_GRADE = {"5m": "B", "15m": "B", "1h": "C", "4h": "C", "1d": "C"}   # حداقل درجه برای ارسال هر تایم‌فریم
TW_MIN_MULT = 3.0          # اندازه‌ی هر کندل دوقلو حداقل چند برابر کندل قبل از آن‌ها باشد
TW_MAX_COVER = 0.5         # هر کندل قبلی حداکثر چه کسری از هر کندل دوقلو را بپوشاند
TW_PREV_N = 3              # تعداد کندل‌های قبلی که بررسی می‌شود
TW_TOL_ATR = 0.15          # اختلاف مجاز دو کف/سقف (به‌صورت ضریبی از ATR)
TW_LOOKBACK = 30           # کف/سقف مشترک باید پایین‌ترین/بالاترین نقطه‌ی چند کندل قبل باشد
TW_MIN_RANGE_ATR = 0.9     # اندازه‌ی هر کندل دوقلو حداقل چند برابر ATR باشد
TW_COOLDOWN_CANDLES = 6    # بعد از هر هشدار، تا چند کندل همان تایم‌فریم و جهت هشدار نده
TW_MAX_LOW_PER_HOUR = 3    # حداکثر هشدار ۵ و ۱۵ دقیقه‌ای در هر ساعت (روی کل ارزها)
TW_OKX = {"5m": "5m", "15m": "15m", "1h": "1H", "4h": "4H", "1d": "1D"}
TW_KU = {"5m": "5min", "15m": "15min", "1h": "1hour", "4h": "4hour", "1d": "1day"}
TW_BN = {"5m": "5m", "15m": "15m", "1h": "1h", "4h": "4h", "1d": "1d"}
TW_MX = {"5m": "5m", "15m": "15m", "1h": "60m", "4h": "4h", "1d": "1d"}
TW_POOL = ThreadPoolExecutor(max_workers=2)
TW_LAST = {}          # (نماد، تایم‌فریم) -> زمان باز شدن آخرین کندل بررسی‌شده
TW_SENT = {}          # (نماد، تایم‌فریم، جهت) -> زمان آخرین هشدار
TW_LOW_LOG = []       # زمان هشدارهای ۵ و ۱۵ دقیقه‌ای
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

# ===================== تشخیص با شرط‌های سخت‌گیرانه =====================
def tw_eval(df):
    """نتیجه: kind (bottom/top یا None)، hint (نوع نزدیک)، fails (دلیل‌های رد شدن) و جزئیات کیفیت."""
    ev = {"kind": None, "hint": None, "fails": []}
    if len(df) < TW_LOOKBACK + 10:
        ev["fails"].append("تاریخچه‌ی کندل کم است")
        return ev
    a, b = df.iloc[-2], df.iloc[-1]
    prev = [df.iloc[-3 - i] for i in range(TW_PREV_N)]
    at = float(atr(df).iloc[-1])
    if not at or np.isnan(at) or at <= 0:
        ev["fails"].append("ATR نامشخص")
        return ev
    ra, rb = float(a.h - a.l), float(b.h - b.l)
    rp = max(float(prev[0].h - prev[0].l), 1e-12)
    if a.c < a.o and b.c > b.o:
        kind = "bottom"
    elif a.c > a.o and b.c < b.o:
        kind = "top"
    else:
        col = lambda c: "سبز" if c.c > c.o else "قرمز" if c.c < c.o else "بدون بدنه"
        ev["fails"].append("رنگ دو کندل آخر مناسب نیست (" + col(a) + "، " + col(b) + ")")
        return ev
    ev["hint"] = kind
    fails = ev["fails"]
    if kind == "bottom":
        d = abs(float(a.l) - float(b.l)) / at
        common = float(min(a.l, b.l))
        ref = float(df.l.iloc[-(TW_LOOKBACK + 2):-2].min())
        if d > TW_TOL_ATR:
            fails.append("اختلاف دو کف " + format(d, ".2f") + " برابر ATR است (باید ≤ " + format(TW_TOL_ATR, ".2f") + " باشد)")
        if common > ref:
            fails.append("کف مشترک پایین‌ترین کف " + str(TW_LOOKBACK) + " کندل قبل نیست")
    else:
        d = abs(float(a.h) - float(b.h)) / at
        common = float(max(a.h, b.h))
        ref = float(df.h.iloc[-(TW_LOOKBACK + 2):-2].max())
        if d > TW_TOL_ATR:
            fails.append("اختلاف دو سقف " + format(d, ".2f") + " برابر ATR است (باید ≤ " + format(TW_TOL_ATR, ".2f") + " باشد)")
        if common < ref:
            fails.append("سقف مشترک بالاترین سقف " + str(TW_LOOKBACK) + " کندل قبل نیست")
    ratio_a, ratio_b = ra / rp, rb / rp
    if min(ratio_a, ratio_b) < TW_MIN_MULT:
        fails.append("اندازه‌ی دو کندل دوقلو " + format(ratio_a, ".1f") + " و " + format(ratio_b, ".1f") +
                     " برابر کندل قبل از آن‌هاست (هر دو باید ≥ " + format(TW_MIN_MULT, ".0f") + " باشد)")
    if min(ra, rb) < TW_MIN_RANGE_ATR * at:
        fails.append("کندل‌های دوقلو نسبت به ATR کوچک‌اند (" + format(min(ra, rb) / at, ".2f") + " برابر ATR)")
    worst, wdesc = 0.0, None
    for i, X in enumerate(prev, 1):
        for nm, C, rc in (("اول", a, ra), ("دوم", b, rb)):
            if rc <= 0:
                continue
            full = max(0.0, min(float(X.h), float(C.h)) - max(float(X.l), float(C.l))) / rc
            body = max(0.0, min(max(float(X.o), float(X.c)), float(C.h)) - max(min(float(X.o), float(X.c)), float(C.l))) / rc
            mv = max(full, body)
            if mv > worst:
                worst, wdesc = mv, (i, nm)
    if worst > TW_MAX_COVER:
        fails.append("کندل قبلیِ شماره‌ی " + str(wdesc[0]) + " " + format(worst * 100, ".0f") + "٪ از کندل " + wdesc[1] +
                     " دوقلو را می‌پوشاند (حداکثر مجاز " + format(TW_MAX_COVER * 100, ".0f") + "٪)")
    avg_v = float(df.v.iloc[-22:-2].mean())
    vol_b = float(b.v) / avg_v if avg_v > 0 else 0.0
    ev.update({"common": common, "a": a, "b": b, "at": at, "ratio_a": ratio_a, "ratio_b": ratio_b,
               "cover": worst, "vol_b": vol_b, "ra": ra, "rb": rb})
    if not fails:
        ev["kind"] = kind
    return ev


def tw_finish(ev, tf):
    """امتیاز و درجه را حساب می‌کند (فقط وقتی الگو کامل است)."""
    score = TW_BASE_SCORE[tf]
    if ev["vol_b"] >= 1.3:
        score += 1
    if min(ev["ratio_a"], ev["ratio_b"]) >= 5:
        score += 1
    if min(ev["ra"], ev["rb"]) >= 1.5 * ev["at"]:
        score += 1
    ev["score"] = score
    ev["grade"] = "A" if score >= 5 else "B" if score >= 3 else "C"
    return ev


# ===================== ساخت پیام و پلن =====================
def tw_build(sym, tf, ev, df):
    a, b = ev["a"], ev["b"]
    at = ev["at"]
    price = float(b.c)
    long = ev["kind"] == "bottom"
    common = ev["common"]
    if long:
        entry = price
        stop = min(common - 0.3 * at, entry - 0.6 * at)
        R = entry - stop
        t1, t2 = entry + 1.5 * R, entry + 2.5 * R
    else:
        entry = price
        stop = max(common + 0.3 * at, entry + 0.6 * at)
        R = stop - entry
        t1, t2 = entry - 1.5 * R, entry - 2.5 * R
    risk_pct = R / entry * 100 if entry else 0
    sig = {"dir": "long" if long else "short", "price": price, "entry": entry, "stop": stop, "t1": t1, "t2": t2,
           "grade": ev["grade"], "risk_pct": risk_pct, "size_pct": min(100.0, 100.0 / risk_pct) if risk_pct > 0 else 0}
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
    L.append("🏅 درجه‌ی اعتماد: " + ev["grade"] + (" (تایم‌فریم کوتاه نویز زیاد دارد)" if tf in ("5m", "15m") else ""))
    L.append("✔️ شرط‌ها: اندازه‌ی دو کندل " + format(ev["ratio_a"], ".1f") + " و " + format(ev["ratio_b"], ".1f") +
             " برابر کندل قبل | کندل‌های قبلی حداکثر " + format(ev["cover"] * 100, ".0f") +
             "٪ از آن‌ها را پوشانده‌اند | حجم کندل دوم " + format(ev["vol_b"], ".1f") + " برابر معمول")
    L.append("")
    L.append("یعنی چه؟ " + ("دو کندل بزرگ پشت‌سرهم به یک کف رسیدند و برگشتند؛ احتمال برگشت صعودی هست."
                          if long else "دو کندل بزرگ پشت‌سرهم به یک سقف رسیدند و برگشتند؛ احتمال برگشت نزولی هست."))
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
    ev = tw_eval(df)
    if ev["fails"]:
        if ev["hint"]:
            nm = "کف" if ev["hint"] == "bottom" else "سقف"
            return "⚠️ شبیه دوقلوی " + nm + " ولی رد شد: " + "؛ ".join(ev["fails"])
        return "❌ " + "؛ ".join(ev["fails"])
    nm = "کف" if ev["kind"] == "bottom" else "سقف"
    return ("✅ دوقلوی " + nm + " کامل است (اندازه‌ی کندل‌ها " + format(ev["ratio_a"], ".1f") + " و " +
            format(ev["ratio_b"], ".1f") + " برابر کندل قبل)")


# ===================== حلقه‌ی اصلی =====================
def tw_check(sym, tf, now_ms=None):
    """یک بار بررسی؛ اگر الگوی تازه و معتبر باشد متن پیام را برمی‌گرداند."""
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
    ev = tw_eval(df)
    if ev["fails"] or not ev["kind"]:
        return None
    ev = tw_finish(ev, tf)
    if TW_RANK[ev["grade"]] < TW_RANK[TW_MIN_GRADE[tf]]:
        return None
    d = "long" if ev["kind"] == "bottom" else "short"
    last = TW_SENT.get((sym, tf, d), 0)
    if time.time() - last < TW_COOLDOWN_CANDLES * ms / 1000.0:
        return None
    if tf in ("5m", "15m"):
        cut = time.time() - 3600
        TW_LOW_LOG[:] = [t for t in TW_LOW_LOG if t >= cut]
        if len(TW_LOW_LOG) >= TW_MAX_LOW_PER_HOUR:
            return None
        TW_LOW_LOG.append(time.time())
    TW_SENT[(sym, tf, d)] = time.time()
    text, sig = tw_build(sym, tf, ev, df)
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
