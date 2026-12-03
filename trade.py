# -*- coding: utf-8 -*-
"""
trade.py : سیگنال خرید/فروش با نقطه‌ی ورود، حد ضرر و اهداف
دستور /signal       ← BTC و ETH
دستور /signal sol   ← هر ارز دیگری که در صرافی‌ها باشد
هر ساعت BTC و ETH خودکار بررسی می‌شوند و فقط وقتی درجه‌ی B یا A باشد (و تکراری نباشد) پیام می‌آید.
نتیجه‌ی همه‌ی سیگنال‌ها ثبت می‌شود و در /stats می‌آید.
"""
import os, re, threading, time, traceback
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

TR_POOL = ThreadPoolExecutor(max_workers=2)
TR_BTN_SIGNAL = "📍 سیگنال خرید/فروش"
TR_BTN_STATS = "📈 آمار نتایج"
TR_RANK = {"A": 3, "B": 2, "C": 1}
TR_MIN_GRADE = (os.environ.get("TRADE_MIN_GRADE", "B") or "B").strip().upper()
if TR_MIN_GRADE not in TR_RANK:
    TR_MIN_GRADE = "B"
TR_AUTO = (os.environ.get("TRADE_AUTO", "1") or "1").strip() != "0"
TR_AUTO_COINS = ("BTC", "ETH")
TR_STORE_FALLBACK = {"trades": []}
TR_S = {"mod": None}


# ===================== ذخیره (از signals.py) =====================
def tr_trades():
    mod = TR_S["mod"]
    if mod is not None:
        return mod.SG_STORE.setdefault("trades", [])
    return TR_STORE_FALLBACK["trades"]


def tr_save():
    mod = TR_S["mod"]
    if mod is not None:
        threading.Thread(target=mod.sg_save, daemon=True).start()


# ===================== داده و تحلیل =====================
def tr_fetch(sym, tf, limit):
    order = MAJOR_ORDER if sym in ("BTC", "ETH") else ALT_ORDER
    coin_nosrc.pop(sym, None)
    rows, _ = get_klines(sym, tf, limit, order)
    if not rows:
        return None, None
    df = pd.DataFrame([r[:6] for r in rows if r[7]], columns=["t", "o", "h", "l", "c", "v"])
    if len(df) < 60:
        return None, None
    return df, float(rows[-1][4])


def tr_score(df):
    votes, pattern, rsi_v = technical_votes(df)
    return sum(v[1] for v in votes) / len(votes), float(rsi_v)


def tr_signal(sym):
    d1, price = tr_fetch(sym, "1h", 200)
    d4, _ = tr_fetch(sym, "4h", 200)
    dd, _ = tr_fetch(sym, "1d", 300)
    if d1 is None or d4 is None or dd is None:
        return {"ok": False, "sym": sym}
    s1, r1 = tr_score(d1)
    s4, r4 = tr_score(d4)
    sd, rd = tr_score(dd)
    comp = 0.3 * s1 + 0.4 * s4 + 0.3 * sd
    sig = {"ok": True, "sym": sym, "price": price, "s1": s1, "s4": s4, "sd": sd, "comp": comp, "r1": r1, "r4": r4,
           "dir": None, "grade": "C", "notes": [], "ts": time.time()}
    if comp >= 0.25 and s4 >= 0.15 and sd >= 0 and s1 >= -0.1:
        sig["dir"] = "long"
    elif comp <= -0.25 and s4 <= -0.15 and sd <= 0 and s1 <= 0.1:
        sig["dir"] = "short"
    if not sig["dir"]:
        return sig
    d = 1 if sig["dir"] == "long" else -1
    atr1 = float(atr(d1).iloc[-1])
    if not atr1 or np.isnan(atr1) or atr1 <= 0:
        atr1 = float((d1.h - d1.l).tail(14).mean())
    pts = 0
    agree = sum(1 for s in (s1, s4, sd) if s * d > 0.1)
    pts += 2 if agree == 3 else 1 if agree == 2 else 0
    if abs(comp) >= 0.4:
        pts += 1
    fr = funding(sym)
    if fr is not None:
        crowded = (d == 1 and fr > 0.05) or (d == -1 and fr < -0.05)
        if crowded:
            sig["notes"].append("فاندینگ " + format(fr, "+.3f") + "%: معامله‌گران زیادی هم‌جهت‌اند و احتمال برگشت ناگهانی بیشتر است")
        else:
            pts += 1
    rsi_ok = (r4 <= 72 and r1 <= 75) if d == 1 else (r4 >= 28 and r1 >= 25)
    if rsi_ok:
        pts += 1
    else:
        sig["notes"].append("RSI در حد افراطی است (۴ ساعته " + format(r4, ".0f") + ")؛ بهتر است منتظر برگشت کوتاه بمانید")
    fg = fear_greed()
    if fg:
        fg_ok = (fg[0] <= 80) if d == 1 else (fg[0] >= 15)
        if fg_ok:
            pts += 1
        else:
            sig["notes"].append("ترس و طمع " + str(fg[0]) + ": در این وضعیت " + ("خرید" if d == 1 else "فروش") + " ریسک بیشتری دارد")
    # سطوح
    if d == 1:
        swing = float(d1.l.tail(24).min())
        entry = price - 0.5 * atr1
        stop = min(swing - 0.3 * atr1, entry - 0.8 * atr1)
        if entry - stop > 3.5 * atr1:
            stop = entry - 3.5 * atr1
            sig["notes"].append("فاصله‌ی حد ضرر زیاد است؛ حجم معامله را کوچک‌تر بگیرید")
        R = entry - stop
        t1, t2 = entry + 1.5 * R, entry + 2.5 * R
        res = float(d1.h.tail(48).max())
        room_ok = res >= entry + 1.2 * R or res <= price
    else:
        swing = float(d1.h.tail(24).max())
        entry = price + 0.5 * atr1
        stop = max(swing + 0.3 * atr1, entry + 0.8 * atr1)
        if stop - entry > 3.5 * atr1:
            stop = entry + 3.5 * atr1
            sig["notes"].append("فاصله‌ی حد ضرر زیاد است؛ حجم معامله را کوچک‌تر بگیرید")
        R = stop - entry
        t1, t2 = entry - 1.5 * R, entry - 2.5 * R
        sup = float(d1.l.tail(48).min())
        room_ok = sup <= entry - 1.2 * R or sup >= price
    if room_ok:
        pts += 1
    else:
        sig["notes"].append("تا اولین مقاومت/حمایت نزدیک جای کافی برای سود نیست؛ نسبت سود به ریسک ضعیف می‌شود")
    grade = "A" if pts >= 6 else "B" if pts >= 4 else "C"
    if not room_ok and grade == "A":
        grade = "B"
    risk_pct = R / entry * 100 if entry else 0
    sig.update({"grade": grade, "pts": pts, "entry": entry, "stop": stop, "t1": t1, "t2": t2, "risk_pct": risk_pct,
                "size_pct": min(100.0, 100.0 / risk_pct) if risk_pct > 0 else 0, "fr": fr})
    return sig


def tr_arrow(s):
    return "📈" if s >= 0.15 else "📉" if s <= -0.15 else "↔️"


def tr_text(sig):
    now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    if not sig["ok"]:
        return "⚠️ داده‌ی کندل " + sig["sym"] + " دریافت نشد."
    L = ["📍 سیگنال " + sig["sym"] + " — " + now + " (تهران)", "قیمت الان: " + price_s(sig["price"]), ""]
    L.append("📊 هماهنگی تایم‌فریم‌ها (از −۱ تا +۱):")
    L.append("  • ۱ ساعته: " + tr_arrow(sig["s1"]) + " " + format(sig["s1"], "+.2f"))
    L.append("  • ۴ ساعته: " + tr_arrow(sig["s4"]) + " " + format(sig["s4"], "+.2f"))
    L.append("  • روزانه: " + tr_arrow(sig["sd"]) + " " + format(sig["sd"], "+.2f"))
    L.append("  • ترکیب: " + format(sig["comp"], "+.2f"))
    L.append("")
    if not sig["dir"]:
        L.append("⏸ پوزیشن: بدون معامله (صبر)")
        L.append("چرا؟ تایم‌فریم‌ها هم‌جهت نیستند یا قدرت جهت کم است؛ ورود در این حالت شانس برنده شدن را پایین می‌آورد.")
        L.append("چه چیزی را منتظر باشید؟ هم‌جهت شدن ۴ ساعته و روزانه با ۱ ساعته (ترکیب بالای +۰٫۲۵ یا پایین −۰٫۲۵).")
        return "\n".join(L)
    long = sig["dir"] == "long"
    L.append(("📈 پوزیشن پیشنهادی: خرید (Long)" if long else "📉 پوزیشن پیشنهادی: فروش (Short)") +
             " | درجه‌ی اعتماد: " + sig["grade"])
    if not long:
        L.append("(اگر معامله‌ی آتی/مارجین ندارید، یعنی وارد خرید نشوید یا بخشی از دارایی را بفروشید.)")
    L.append("📍 نقطه‌ی ورود پیشنهادی: " + price_s(sig["entry"]) + (" (برگشت کوتاه به پایین)" if long else " (برگشت کوتاه به بالا)") +
             "؛ ورود فوری در " + price_s(sig["price"]) + " ریسک بیشتری دارد.")
    L.append("🛑 حد ضرر: " + ("زیر " if long else "بالای ") + price_s(sig["stop"]) + " (ریسک ≈ " + format(sig["risk_pct"], ".1f") + "٪)")
    L.append("🎯 هدف ۱: " + price_s(sig["t1"]) + " (نصف حجم را آنجا ببندید) | هدف ۲: " + price_s(sig["t2"]))
    L.append("⚖️ نسبت سود به ریسک: ۱٫۵ برابر برای هدف ۱ و ۲٫۵ برابر برای هدف ۲")
    L.append("💰 مدیریت سرمایه: با ریسک ۱٪ از کل سرمایه، اندازه‌ی معامله ≈ " + format(sig["size_pct"], ".0f") + "٪ سرمایه (بدون اهرم)")
    L.append("⏱ اعتبار سیگنال ۱۲ ساعت است. اگر قبل از رسیدن به ورود، قیمت به هدف ۱ رسید، دنبالش نکنید.")
    if sig["notes"]:
        L.append("")
        L.append("⚠️ احتیاط‌ها:")
        L += ["  • " + n for n in sig["notes"]]
    L.append("\nاین یک تحلیل آماری است، تضمین سود نیست و توصیه‌ی مالی نیست.")
    return "\n".join(L)

# ===================== ثبت و پیگیری نتیجه =====================
def tr_record(sig):
    rec = {"sym": sig["sym"], "dir": sig["dir"], "grade": sig["grade"], "ts": sig["ts"], "price0": sig["price"],
           "entry": sig["entry"], "stop": sig["stop"], "t1": sig["t1"], "t2": sig["t2"], "fill_t": None,
           "result": None, "r": None}
    tr_trades().append(rec)
    tr_save()


def tr_recent_same(sym, direction, hours):
    cut = time.time() - hours * 3600
    return any(t["sym"] == sym and t["dir"] == direction and t["ts"] >= cut for t in tr_trades())


def tr_update_one(t):
    sym = t["sym"]
    coin_nosrc.pop(sym, None)
    hours = int((time.time() - t["ts"]) / 3600) + 3
    order = MAJOR_ORDER if sym in ("BTC", "ETH") else ALT_ORDER
    rows, _ = get_klines(sym, "1h", max(4, min(hours, 100)), order)
    if not rows:
        return False
    long = t["dir"] == "long"
    R = abs(t["entry"] - t["stop"])
    filled = t.get("fill_t") is not None
    fill_t = t.get("fill_t")
    result, rr = None, None
    for r in rows:
        if r[0] < t["ts"] * 1000:
            continue
        t_end = (r[0] / 1000.0 + 3600 - t["ts"]) / 3600.0
        hi, lo, cl = float(r[2]), float(r[3]), float(r[4])
        if not filled:
            if t_end > 12:
                result, rr = "unfilled", 0.0
                break
            touched = lo <= t["entry"] if long else hi >= t["entry"]
            missed = hi >= t["t1"] if long else lo <= t["t1"]
            if touched:
                filled, fill_t = True, t_end
                if (long and lo <= t["stop"]) or (not long and hi >= t["stop"]):
                    result, rr = "stop", -1.0
                    break
                continue
            if missed:
                result, rr = "missed", 0.0
                break
            continue
        if (long and lo <= t["stop"]) or (not long and hi >= t["stop"]):
            result, rr = "stop", -1.0
            break
        if (long and hi >= t["t1"]) or (not long and lo <= t["t1"]):
            result, rr = "t1", 1.5
            break
        if t_end - fill_t > 48:
            result = "open"
            rr = ((cl - t["entry"]) / R if long else (t["entry"] - cl) / R) if R > 0 else 0.0
            break
    t["fill_t"] = fill_t
    if result:
        t["result"], t["r"] = result, rr
    return True


def tr_update_all():
    todo = [t for t in tr_trades() if t.get("result") is None and time.time() - t["ts"] >= 3600]
    changed = False
    for t in todo:
        try:
            if tr_update_one(t):
                changed = True
        except Exception:
            traceback.print_exc()
    if changed:
        tr_save()


def tr_stats_text():
    tl = list(tr_trades())
    done = [t for t in tl if t.get("result")]
    if not tl:
        return "📍 آمار سیگنال‌های خرید/فروش\nهنوز سیگنالی ثبت نشده است."
    filled = [t for t in done if t["result"] in ("t1", "stop", "open")]
    skipped = [t for t in done if t["result"] in ("unfilled", "missed")]
    L = ["📍 آمار واقعی سیگنال‌های خرید/فروش (BTC، ETH و ...)",
         "کل سیگنال‌های ثبت‌شده: " + str(len(tl)) + " | تمام‌شده: " + str(len(done)) + " | هنوز در جریان: " + str(len(tl) - len(done)),
         "ورود پیشنهادی فعال شد: " + str(len(filled)) + " | بدون ورود (قیمت برنگشت یا از هدف گذشت): " + str(len(skipped)), ""]
    if filled:
        wins = sum(1 for t in filled if t["result"] == "t1")
        stops = sum(1 for t in filled if t["result"] == "stop")
        avg_r = float(np.mean([t["r"] for t in filled]))
        L.append("نتیجه‌ی ورودها: به هدف ۱ رسید " + str(wins) + " | حد ضرر خورد " + str(stops) + " | باز/نامشخص " +
                 str(len(filled) - wins - stops))
        L.append("میانگین سود/زیان هر معامله: " + format(avg_r, "+.2f") + " برابر ریسک (R). عدد مثبت یعنی روش در این نمونه سودده بوده.")
        for gr in ("A", "B", "C"):
            g = [t for t in filled if t["grade"] == gr]
            if g:
                L.append("  • درجه " + gr + ": " + str(len(g)) + " معامله | موفق " +
                         format(sum(1 for t in g if t["result"] == "t1") / len(g) * 100, ".0f") + "٪ | میانگین " +
                         format(float(np.mean([t["r"] for t in g])), "+.2f") + "R")
        for d, nm in (("long", "خرید"), ("short", "فروش")):
            g = [t for t in filled if t["dir"] == d]
            if g:
                L.append("  • " + nm + ": " + str(len(g)) + " معامله | میانگین " + format(float(np.mean([t["r"] for t in g])), "+.2f") + "R")
    L.append("\n⚠️ تا حدود ۳۰ معامله‌ی تمام‌شده به این عددها اعتماد نکنید. نتیجه با کندل ساعتی و تقریبی اندازه‌گیری می‌شود "
             "(اگر حد ضرر و هدف در یک کندل خورد، حد ضرر حساب می‌شود). توصیه‌ی مالی نیست.")
    return "\n".join(L)


# ===================== اجرا =====================
def tr_run_signal(coins):
    for sym in coins:
        try:
            sig = tr_signal(sym)
            send(tr_text(sig))
            if sig.get("ok") and sig.get("dir") and not tr_recent_same(sym, sig["dir"], 4):
                tr_record(sig)
        except Exception:
            traceback.print_exc()
            send("⚠️ خطا در تحلیل " + sym)


def tr_auto_check():
    for sym in TR_AUTO_COINS:
        try:
            sig = tr_signal(sym)
            if not (sig.get("ok") and sig.get("dir")):
                continue
            if TR_RANK[sig["grade"]] < TR_RANK[TR_MIN_GRADE]:
                continue
            if tr_recent_same(sym, sig["dir"], 12):
                continue
            today = datetime.now(TZ).date()
            n = sum(1 for t in tr_trades() if t["sym"] == sym and datetime.fromtimestamp(t["ts"], TZ).date() == today)
            if n >= 3:
                continue
            send("🔔 سیگنال خودکار\n" + tr_text(sig))
            tr_record(sig)
        except Exception:
            traceback.print_exc()


def tr_loop():
    time.sleep(180)
    last_auto = 0.0
    last_upd = 0.0
    while True:
        try:
            if time.time() - last_upd > 1200:
                last_upd = time.time()
                tr_update_all()
            if TR_AUTO and time.time() - last_auto > 3600:
                last_auto = time.time()
                tr_auto_check()
        except Exception:
            traceback.print_exc()
        time.sleep(60)


def tr_handle_update(u):
    m = u.get("message") or {}
    raw = (m.get("text") or "").strip()
    low = raw.lower().split("@")[0]
    is_sig = low == "/signal" or low.startswith("/signal ") or raw == TR_BTN_SIGNAL
    is_stats = raw == TR_BTN_STATS
    if not (is_sig or is_stats):
        return
    cid = str(m.get("chat", {}).get("id", ""))
    allowed = CHAT_ID or str((state or {}).get("chat_id") or "")
    if allowed and cid != str(allowed):
        return
    if time.time() - m.get("date", 0) > 180:
        return
    if is_stats:
        mod = TR_S["mod"]
        if mod is not None:
            TR_POOL.submit(guarded, mod.sg_send_stats)
        else:
            TR_POOL.submit(guarded, lambda: send(tr_stats_text()))
        return
    arg = raw.split(None, 1)[1].strip().upper() if " " in raw and raw != TR_BTN_SIGNAL else ""
    coins = [re.sub(r"[^A-Z0-9]", "", arg)] if arg else ["BTC", "ETH"]
    coins = [c for c in coins if c]
    send("⏳ در حال تحلیل چند تایم‌فریم " + "، ".join(coins) + " … (حدود ۳۰ ثانیه)")
    TR_POOL.submit(guarded, tr_run_signal, coins)


def install(g):
    try:
        import signals
        TR_S["mod"] = signals
        orig = signals.sg_send_stats

        def both():
            orig()
            send(tr_stats_text())

        signals.sg_send_stats = both
    except Exception:
        traceback.print_exc()
    try:
        import extra
        extra.PP_KEYS.insert(2, [TR_BTN_SIGNAL, TR_BTN_STATS])
        extra.PP_BTN[TR_BTN_SIGNAL] = "/signal"
        extra.PP_BTN[TR_BTN_STATS] = "/stats"
        extra.PP_COMMANDS[:0] = [("signal", "سیگنال خرید/فروش با ورود، حد ضرر و هدف"),
                                 ("stats", "آمار واقعی نتیجه‌ی سیگنال‌ها"),
                                 ("alerts", "نتیجه‌ی هشدارهای ۴۸ ساعت اخیر")]
    except Exception:
        traceback.print_exc()
    tg0 = g["tg"]

    def tg_tr(method, **kw):
        r = tg0(method, **kw)
        if method == "getUpdates":
            try:
                if r and r.get("ok"):
                    for u in r.get("result", []):
                        tr_handle_update(u)
            except Exception:
                traceback.print_exc()
        return r

    g["tg"] = tg_tr
    globals().update({k: v for k, v in g.items() if not k.startswith("__") and not k.startswith("tr_")})
    threading.Thread(target=tr_loop, daemon=True).start()
    g["log"]("افزونه‌ی سیگنال خرید/فروش فعال شد؛ ارسال خودکار: " + ("روشن" if TR_AUTO else "خاموش"))
