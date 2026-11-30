# -*- coding: utf-8 -*-
"""
extra.py : افزونه‌ی run.py
۱) /pumps : پامپ‌های ۵۰٪+ در حدود ۱۰ روز اخیر + الگوی مشترک ۲۴ ساعت قبل (با گروه کنترل)
۲) /clues : امتیاز سرنخ‌های پیش‌پامپ برای یک ارز، یا اسکن بازار (/clues scan)
۳) منوی دستورها و دکمه‌های پایین صفحه (بدون نیاز به تایپ /start)
"""
import re, time, threading, traceback
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

PP_MIN_GAIN = 0.50
PP_POOL = ThreadPoolExecutor(max_workers=2)
PP_LIFT = {}
PP_LAST = {}
PP_CATALYST = re.compile(r"\b(listing|listed|lists|launch|launches|launched|mainnet|airdrop|campaign|binance wallet|"
                         r"partnership|upgrade|burn|buyback|etf|testnet|tge|rebrand)\b")


def install(g):
    globals().update({k: v for k, v in g.items() if not k.startswith("__")})
    g["poll_commands"] = pp_poll_commands
    threading.Thread(target=pp_setup_menu, daemon=True).start()
    log("افزونه‌ی الگوی پیش‌پامپ فعال شد")


# ===================== منو و دکمه‌ها =====================
PP_COMMANDS = [
    ("analysis", "تحلیل ۳ ساعته ۱۵ ارز برتر + FLOKI"),
    ("news", "اخبار مهم اقتصادی"),
    ("pumps", "پامپ‌های ۱۰ روز اخیر و الگوی مشترک"),
    ("clues", "سرنخ‌های پیش‌پامپ (ارز یا اسکن بازار)"),
    ("coin", "بررسی کامل یک ارز"),
    ("report", "گزارش BTC و ETH"),
    ("status", "وضعیت ربات"),
    ("help", "راهنما و دکمه‌ها"),
]
PP_KEYS = [["📊 تحلیل ۳ ساعته", "📰 اخبار مهم"],
           ["🔥 پامپ‌های اخیر", "🔎 سرنخ پیش‌پامپ"],
           ["📈 گزارش BTC/ETH", "ℹ️ وضعیت"],
           ["🔬 بررسی ارز"]]
PP_BTN = {"📊 تحلیل ۳ ساعته": "/analysis", "📰 اخبار مهم": "/news", "🔥 پامپ‌های اخیر": "/pumps",
          "🔎 سرنخ پیش‌پامپ": "/clues scan", "📈 گزارش BTC/ETH": "/report", "ℹ️ وضعیت": "/status",
          "🔬 بررسی ارز": "/coinhelp"}
PP_HELP = ("✅ ربات فعال است. دیگر لازم نیست دستور تایپ کنید؛ از دکمه‌های پایین یا دکمه‌ی «Menu» کنار کادر پیام استفاده کنید.\n\n"
           "📊 تحلیل ۳ ساعته ← ۱۵ ارز برتر + FLOKI و روند بازار\n"
           "📰 اخبار مهم ← فقط خبرهای نارنجی و قرمز\n"
           "🔥 پامپ‌های اخیر ← ارزهای ۵۰٪+ در ۱۰ روز اخیر و الگوی مشترکشان\n"
           "🔎 سرنخ پیش‌پامپ ← اسکن بازار؛ برای یک ارز: /clues نام\n"
           "🔬 بررسی ارز ← نام یا نماد را بفرستید (مثلاً pepe)\n"
           "📈 گزارش BTC/ETH و ℹ️ وضعیت")


def pp_setup_menu():
    time.sleep(5)
    try:
        cmds = [{"command": c, "description": d} for c, d in PP_COMMANDS]
        tg("setMyCommands", json={"commands": cmds})
        tg("setChatMenuButton", json={"menu_button": {"type": "commands"}})
    except Exception:
        traceback.print_exc()


def pp_send_keyboard(text):
    cid = state["chat_id"]
    if not cid:
        return
    tg("sendMessage", json={"chat_id": cid, "text": text,
                            "reply_markup": {"keyboard": [[{"text": t} for t in row] for row in PP_KEYS],
                                             "resize_keyboard": True, "is_persistent": True}})


# ===================== داده‌ها =====================
def pp_markets_pages(pages=3):
    out = []
    for p in range(1, pages + 1):
        st, d = cg("/coins/markets", {"vs_currency": "usd", "order": "volume_desc", "per_page": 250, "page": p,
                                       "price_change_percentage": "24h,7d,14d", "sparkline": "false"})
        if st == 200 and isinstance(d, list):
            out += d
        time.sleep(3)
    return out


def pp_norm(c):
    return {"id": c.get("id"), "sym": (c.get("symbol") or "").upper(), "name": c.get("name"),
            "mcap": c.get("market_cap"), "vol": c.get("total_volume"), "circ": c.get("circulating_supply"),
            "tot": c.get("total_supply"), "mx": c.get("max_supply"), "fdv": c.get("fully_diluted_valuation"),
            "rank": c.get("market_cap_rank"), "c24": pc(c, "24h"), "c7": pc(c, "7d"), "c14": pc(c, "14d"),
            "price": c.get("current_price")}


def pp_is_small(m):
    s = (m["sym"] or "").lower()
    if not s or s in STABLES or "usd" in s or SKIP_NAME.search(m["name"] or ""):
        return False
    if (m["vol"] or 0) < 200000:
        return False
    mc = m["mcap"] or 0
    return mc == 0 or 1e6 <= mc <= 1.5e9


def pp_hourly(sym, limit=250):
    coin_nosrc.pop(sym, None)
    rows, _ = get_klines(sym, "1h", limit, ALT_ORDER)
    if not rows:
        return None
    df = pd.DataFrame([r[:6] for r in rows if r[7]], columns=["t", "o", "h", "l", "c", "v"])
    return df if len(df) >= 60 else None

# ===================== ویژگی‌ها =====================
def pp_features(df, T):
    n = len(df)
    T = min(T, n)
    if T < 48:
        return None
    v = df.v.values.astype(float)
    c = df.c.values.astype(float)
    h = df.h.values.astype(float)
    l = df.l.values.astype(float)
    a0 = max(0, T - 24)
    b0 = max(0, a0 - 168)
    if a0 - b0 < 24:
        return None
    pre, base = slice(a0, T), slice(b0, a0)
    volb = v[base].mean()
    if volb <= 0:
        return None
    medb = float(np.median(v[base]))
    c_prev = c[max(0, T - 25)]

    def apct(sl):
        return float(np.mean((h[sl] - l[sl]) / np.maximum(c[sl], 1e-18)))

    ab = apct(base)
    hi_prior = h[max(0, T - 240):T].max()
    return {"ratio": float(v[pre].mean() / volb),
            "peak_mult": float(v[pre].max() / medb) if medb > 0 else None,
            "move24": float(c[T - 1] / c_prev - 1) if c_prev > 0 else 0.0,
            "comp": float(apct(pre) / ab) if ab > 0 else None,
            "dd": float(c[T - 1] / hi_prior - 1) if hi_prior > 0 else 0.0}


def pp_find_pump(df, min_gain=PP_MIN_GAIN):
    lows = df.l.values.astype(float)
    highs = df.h.values.astype(float)
    run_min, run_idx, best = lows[0], 0, None
    for i in range(1, len(df)):
        if lows[i] < run_min:
            run_min, run_idx = lows[i], i
        if run_min <= 0 or i <= run_idx:
            continue
        gain = highs[i] / run_min - 1
        if best is None or gain > best["gain"]:
            best = {"gain": gain, "base": run_idx, "peak": i, "base_px": run_min, "peak_px": highs[i]}
    if not best or best["gain"] < min_gain:
        return None
    return best


def pp_hour_flags(ts_ms):
    ts = pd.to_datetime(int(ts_ms), unit="ms", utc=True)
    return ts.hour >= 19 or ts.hour <= 5 or ts.weekday() >= 5, ts


def pp_flags(f, lowliq):
    return {"vol_surge": f["ratio"] >= 2.0,
            "acc_flat": f["ratio"] >= 1.5 and abs(f["move24"]) <= 0.10,
            "compress": f["comp"] is not None and f["comp"] <= 0.75,
            "rebound": f["dd"] <= -0.30,
            "lowliq": bool(lowliq)}


def pp_analyze_pump(df, sym):
    pk = pp_find_pump(df)
    if not pk:
        return None
    c = df.c.values.astype(float)
    v = df.v.values.astype(float)
    T = pk["base"] + 1
    for j in range(pk["base"], pk["peak"] + 1):
        if c[j] >= pk["base_px"] * 1.10:
            T = j
            break
    f = pp_features(df, T)
    if not f:
        return None
    span = pk["peak_px"] - pk["base_px"]
    retr = min(1.0, max(0.0, (pk["peak_px"] - c[-1]) / span)) if span > 0 else 0.0
    pre_mean = v[max(0, T - 24):T].mean()
    ign = float(v[T:T + 6].mean() / pre_mean) if pre_mean > 0 else None
    low, ts = pp_hour_flags(df.t.iloc[T])
    out = {"sym": sym, "gain": pk["gain"], "hours_to_peak": int(pk["peak"] - T), "retrace": float(retr),
           "ign_mult": ign, "date": ts.strftime("%m-%d %H:%M")}
    out.update(f)
    out["flags"] = pp_flags(f, low)
    out["fast"] = out["hours_to_peak"] <= 8
    out["retraced"] = out["retrace"] >= 0.5
    return out


def pp_control_flags(df):
    res = []
    n = len(df)
    for back in (60, 110, 160):
        T = n - back
        f = pp_features(df, T)
        if f:
            low, _ = pp_hour_flags(df.t.iloc[T])
            res.append(pp_flags(f, low))
    return res


def pp_pct(x):
    return format(x * 100, ".0f") + "%"


def pp_med(vals):
    vals = [x for x in vals if x is not None and not (isinstance(x, float) and np.isnan(x))]
    return float(np.median(vals)) if vals else None


# ===================== /pumps =====================
PP_FLAG_FA = {"vol_surge": "حجم ۲۴ ساعت قبل ≥ ۲ برابر هفته‌ی قبلش",
              "acc_flat": "حجم بالا ولی قیمت تقریباً ثابت (±۱۰٪) = جمع‌آوری",
              "compress": "نوسان ۲۴ ساعت قبل کمتر از معمول",
              "rebound": "≥ ۳۰٪ زیر سقف قبلی (بعد از ریزش)",
              "lowliq": "شروع در شب (UTC) یا آخر هفته (نقدینگی کم)"}


def pp_scan_pump(m):
    try:
        df = pp_hourly(m["sym"], 250)
        if df is None:
            return None
        r = pp_analyze_pump(df, m["sym"])
        if r:
            r["mcap"], r["vol_now"] = m["mcap"], m["vol"]
        return r
    except Exception:
        return None


def pp_scan_ctrl(m):
    try:
        df = pp_hourly(m["sym"], 250)
        if df is None or pp_find_pump(df):
            return []
        return pp_control_flags(df)
    except Exception:
        return []


def pp_pumps_report():
    send("⏳ در حال بررسی پامپ‌های ۱۰ روز اخیر با کندل‌های ساعتی … (حدود ۲ تا ۴ دقیقه)")
    mk = [pp_norm(c) for c in pp_markets_pages(3)]
    small = [m for m in mk if pp_is_small(m)]

    def chg(m):
        return max([x for x in (m["c24"], m["c7"], m["c14"]) if x is not None] or [0])

    short = sorted([m for m in small if chg(m) >= 30], key=lambda m: -chg(m))[:70]
    ctrl_src = [m for m in small if chg(m) < 12][:40]
    if not short:
        send("⚠️ داده‌ی کافی از CoinGecko نیامد (محدودیت درخواست). چند دقیقه بعد دوباره امتحان کنید.")
        return
    with ThreadPoolExecutor(max_workers=6) as ex:
        res = list(ex.map(pp_scan_pump, short))
        ctl = list(ex.map(pp_scan_ctrl, ctrl_src))
    pumped = sorted([r for r in res if r], key=lambda r: -r["gain"])
    ctrl = [f for lst in ctl for f in lst]
    if not pumped:
        send("هیچ ارزی با رشد ۵۰٪+ در ۱۰ روز اخیر پیدا نشد (یا داده‌ی کندل در دسترس نبود).")
        return
    N = len(pumped)
    lines = ["🔥 پامپ‌های ۵۰٪+ در حدود ۱۰ روز اخیر: " + str(N) + " ارز (از " + str(len(short)) + " ارز بررسی‌شده)\n"]
    for r in pumped[:12]:
        lines.append(r["sym"] + " +" + format(r["gain"] * 100, ".0f") + "% | شروع " + r["date"] + " UTC | حجم ۲۴س قبل ×" +
                     format(r["ratio"], ".1f") + " | قیمت ۲۴س قبل " + format(r["move24"] * 100, "+.0f") + "% | قله بعد از " +
                     str(r["hours_to_peak"]) + " ساعت | پس‌دادن " + pp_pct(r["retrace"]))
    send("\n".join(lines))

    rate_p = {k: sum(1 for r in pumped if r["flags"][k]) / N for k in PP_FLAG_FA}
    rate_c = {k: (sum(1 for f in ctrl if f[k]) / len(ctrl)) if ctrl else None for k in PP_FLAG_FA}
    lift = {}
    for k in PP_FLAG_FA:
        if rate_c[k] is not None:
            lift[k] = rate_p[k] / max(rate_c[k], 0.05)
    PP_LIFT.clear()
    PP_LIFT.update(lift)
    PP_LAST.update({"n": N, "ctrl": len(ctrl), "time": time.time()})

    L = ["🧬 الگوی ۲۴ ساعت قبل از شروع پامپ (" + str(N) + " ارز، مقایسه با " + str(len(ctrl)) + " نمونه‌ی ارز عادی)\n"]
    for k, fa in PP_FLAG_FA.items():
        line = "• " + fa + ": " + pp_pct(rate_p[k]) + " از پامپ‌ها"
        if rate_c[k] is not None:
            line += " | " + pp_pct(rate_c[k]) + " از ارزهای عادی | " + format(lift[k], ".1f") + " برابر"
        L.append(line)
    L.append("")
    L.append("📏 میانه‌ها: حجم قبل ×" + format(pp_med([r["ratio"] for r in pumped]) or 0, ".1f") +
             " | حرکت قیمت ۲۴س قبل " + format((pp_med([r["move24"] for r in pumped]) or 0) * 100, "+.0f") + "%" +
             " | زمان تا قله " + format(pp_med([r["hours_to_peak"] for r in pumped]) or 0, ".0f") + " ساعت" +
             " | پس‌دادن بعد از قله " + pp_pct(pp_med([r["retrace"] for r in pumped]) or 0))
    ign = pp_med([r["ign_mult"] for r in pumped])
    if ign:
        L.append("حجم ۶ ساعت اول پامپ ≈ ×" + format(ign, ".1f") + " نسبت به ۲۴ ساعت قبلش")
    strong = [PP_FLAG_FA[k] for k in PP_FLAG_FA if rate_p[k] >= 0.4 and lift.get(k, 1) >= 1.4]
    L.append("")
    if strong:
        L.append("✅ الگوی مشترکی که در این داده‌ها دیده شد:")
        L += ["  - " + s for s in strong]
    else:
        L.append("⚠️ در این نمونه الگوی قوی و متمایزکننده پیدا نشد (سرنخ‌ها در ارزهای عادی هم رایج بودند).")
    fast = sum(1 for r in pumped if r["fast"]) / N
    back = sum(1 for r in pumped if r["retraced"]) / N
    L.append("")
    L.append("⏱ " + pp_pct(fast) + " از پامپ‌ها ظرف ۸ ساعت به قله رسیدند و " + pp_pct(back) +
             " بیش از نیمی از رشد را پس دادند.")
    L.append("\nℹ️ محدودیت‌ها: فقط ارزهای قابل‌دسترس در Binance/MEXC/OKX/KuCoin بررسی می‌شوند. اثر خبر/کمپین و اهرم "
             "در این بخش دیده نمی‌شود (در /clues جداگانه می‌آید). نمونه کوچک است و این‌ها همبستگی‌اند، نه علت قطعی. "
             "توصیه‌ی مالی نیست.")
    send("\n".join(L))

# ===================== /clues =====================
def pp_scale(x, steps):
    """steps: لیست (آستانه، امتیاز) از بزرگ به کوچک"""
    for th, sc in steps:
        if x >= th:
            return sc
    return 0.0


def pp_base_components(m, f, now_dt):
    comps = []
    mcap, vol = m.get("mcap") or 0, m.get("vol") or 0
    s = 1.0 if 0 < mcap < 50e6 else 0.6 if 0 < mcap < 200e6 else 0.25 if 0 < mcap < 1e9 else 0.0
    if vol < 5e6:
        s = min(1.0, s + 0.3)
    comps.append(("thin", s, 15, "ارزش بازار " + money(mcap) + " | حجم ۲۴س " + money(vol)))

    r, mv = f["ratio"], f["move24"]
    if r >= 2 and abs(mv) <= 0.08:
        s = 1.0
    elif r >= 1.5 and abs(mv) <= 0.12:
        s = 0.6
    elif r >= 2.5:
        s = 0.4
    else:
        s = 0.0
    comps.append(("acc", s, 25, "حجم ۲۴س اخیر ×" + format(r, ".1f") + " هفته‌ی قبل، قیمت " + format(mv * 100, "+.0f") + "%"))

    cp = f["comp"]
    s = 0.0 if cp is None else 1.0 if cp <= 0.6 else 0.6 if cp <= 0.8 else 0.0
    comps.append(("comp", s, 10, "نوسان " + ("نامشخص" if cp is None else format(cp, ".2f") + "× معمول")))

    dd = f["dd"]
    s = 1.0 if dd <= -0.6 else 0.6 if dd <= -0.3 else 0.2 if dd <= -0.15 else 0.0
    comps.append(("rebound", s, 10, format(dd * 100, ".0f") + "% زیر سقف ۱۰ روز اخیر"))

    circ, tot, mx, fdv = m.get("circ"), m.get("tot"), m.get("mx"), m.get("fdv")
    base_s = mx or tot
    if circ and base_s:
        ratio = circ / base_s
        s = 1.0 if ratio < 0.3 else 0.6 if ratio < 0.5 else 0.0
        note = format(ratio * 100, ".0f") + "% عرضه در گردش"
        if fdv and mcap and fdv / mcap > 3:
            s = min(1.0, s + 0.3)
            note += " | FDV " + format(fdv / mcap, ".1f") + "× ارزش بازار"
        comps.append(("float", s, 10, note))
    low = now_dt.hour >= 19 or now_dt.hour <= 5 or now_dt.weekday() >= 5
    comps.append(("timing", 1.0 if low else 0.0, 5, "الان ساعت کم‌نقدینگی (شب UTC/آخر هفته) است" if low else "ساعت پرنقدینگی"))
    return comps


def pp_oi_change(sym):
    st, d = http_json("https://www.okx.com/api/v5/rubik/stat/contracts/open-interest-volume", {"ccy": sym, "period": "1H"})
    try:
        if st == 200 and d and d.get("code") == "0" and d.get("data"):
            rows = d["data"]
            now_oi = float(rows[0][1])
            old_oi = float(rows[min(24, len(rows) - 1)][1])
            if old_oi > 0:
                return now_oi / old_oi - 1
    except Exception:
        pass
    return None


def pp_extra_components(sym, m, feeds, trending_ids):
    comps = []
    fr = funding(sym)
    if fr is not None:
        s = 1.0 if fr <= -0.01 else 0.7 if fr <= 0 else 0.3 if fr <= 0.01 else 0.0
        note = "فاندینگ " + format(fr, "+.4f") + "%"
        oi = pp_oi_change(sym)
        if oi is not None:
            note += " | OI ۲۴س " + format(oi * 100, "+.0f") + "%"
            if oi >= 0.10:
                s = min(1.0, s + 0.3)
        comps.append(("lev", s, 15, note))
    name = (m.get("name") or "").lower().strip()
    keys = [re.escape(name)] if len(name) >= 3 else []
    if len(sym) >= 3 and sym.lower() not in AMBIG_SYM:
        keys.append(re.escape(sym.lower()))
    sites = cat = 0
    if keys and feeds:
        rx = re.compile(r"\b(" + "|".join(keys) + r")\b")
        for site, items in feeds:
            hits = [t for t in items if rx.search(t)]
            if hits:
                sites += 1
                if any(PP_CATALYST.search(t) for t in hits):
                    cat += 1
    s = 0.6 if sites >= 3 else 0.3 if sites >= 1 else 0.0
    if cat >= 1:
        s += 0.4
    trend = m.get("id") in trending_ids
    if trend:
        s += 0.3
    comps.append(("attn", min(1.0, s), 15, str(sites) + " سایت خبری " + ("(با کلمه‌ی کاتالیست)" if cat else "") +
                  (" | ترند CoinGecko" if trend else "")))
    return comps


def pp_total(comps):
    w_adj = {}
    for key, fk in (("acc", "acc_flat"), ("comp", "compress"), ("rebound", "rebound")):
        if fk in PP_LIFT:
            w_adj[key] = float(np.clip(PP_LIFT[fk] / 1.5, 0.4, 1.5))
    tw = sw = 0.0
    for key, s, w, note in comps:
        w2 = w * w_adj.get(key, 1.0)
        tw += w2
        sw += w2 * s
    return 100.0 * sw / tw if tw else 0.0


PP_NAMES = {"thin": "نقدینگی/اندازه‌ی کوچک", "acc": "جمع‌آوری (حجم↑ قیمت ثابت)", "comp": "نوسان کم‌شده",
            "rebound": "بعد از ریزش", "float": "عرضه‌ی در گردش/FDV", "timing": "زمان‌بندی", "lev": "اهرم (فاندینگ/OI)",
            "attn": "توجه/کاتالیست"}


def pp_type(comps, f):
    d = {k: s for k, s, w, n in comps}
    if d.get("attn", 0) >= 0.7 and f["ratio"] >= 1.5:
        return "کاتالیستی/خبری"
    if d.get("acc", 0) >= 0.6 and d.get("attn", 0) < 0.4:
        return "پیش‌انباشت بی‌خبر (مشکوک: وال یا پامپ سازمان‌یافته)"
    if d.get("lev", 0) >= 0.7 and d.get("rebound", 0) >= 0.6:
        return "فشار شورت بعد از ریزش"
    return "سیگنال ضعیف"


def pp_block(m, f, comps, score):
    L = ["🔎 " + (m.get("sym") or "?") + " (" + str(m.get("name")) + ") | امتیاز پیش‌پامپ: " + format(score, ".0f") +
         "/۱۰۰ | نوع: " + pp_type(comps, f)]
    for key, s, w, note in comps:
        if s >= 0.5:
            L.append("  ✅ " + PP_NAMES[key] + ": " + note)
        elif s > 0:
            L.append("  ⚠️ " + PP_NAMES[key] + " (ضعیف): " + note)
    if f["move24"] >= 0.25:
        L.append("  ⏰ قیمت ۲۴ ساعت اخیر " + format(f["move24"] * 100, "+.0f") + "% رفته؛ ممکن است پامپ شروع شده باشد.")
    return "\n".join(L)


def pp_stage1(m):
    try:
        df = pp_hourly(m["sym"], 250)
        if df is None:
            return None
        f = pp_features(df, len(df))
        if not f:
            return None
        comps = pp_base_components(m, f, datetime.now(timezone.utc))
        return {"m": m, "f": f, "comps": comps, "score": pp_total(comps)}
    except Exception:
        return None


def pp_trending_ids():
    st, d = cg("/search/trending")
    try:
        return {x["item"]["id"] for x in (d or {}).get("coins", [])}
    except Exception:
        return set()


def pp_clues_scan():
    send("⏳ در حال اسکن بازار برای سرنخ‌های پیش‌پامپ … (حدود ۳ تا ۵ دقیقه)")
    mk = [pp_norm(c) for c in pp_markets_pages(2)]
    small = [m for m in mk if pp_is_small(m) and (m["vol"] or 0) >= 300000][:120]
    with ThreadPoolExecutor(max_workers=8) as ex:
        s1 = [r for r in ex.map(pp_stage1, small) if r]
    s1.sort(key=lambda r: -r["score"])
    top = s1[:20]
    feeds, _ = analysis_feeds()
    trending = pp_trending_ids()
    out = []
    for r in top:
        r["comps"] = r["comps"] + pp_extra_components(r["m"]["sym"], r["m"], feeds, trending)
        r["score"] = pp_total(r["comps"])
        out.append(r)
    out.sort(key=lambda r: -r["score"])
    head = "🔎 اسکن سرنخ‌های پیش‌پامپ | " + str(len(s1)) + " ارز بررسی شد"
    if PP_LIFT:
        head += " | وزن‌ها با آخرین /pumps تنظیم شد"
    blocks = [pp_block(r["m"], r["f"], r["comps"], r["score"]) for r in out[:8]]
    send(head + "\n\n" + "\n\n".join(blocks) +
         "\n\n⚠️ این یک فهرست پیگیری است، نه سیگنال خرید. امتیاز بالا یعنی چند سرنخ هم‌زمان هست، نه اینکه پامپ حتماً می‌شود.")


def pp_clues_coin(q):
    send("⏳ در حال بررسی سرنخ‌های «" + q + "» …")
    cid, alts = resolve(q)
    if not cid:
        send("❌ ارزی پیدا نشد. نماد انگلیسی یا اسم کامل را بنویسید.")
        return
    st, d = cg("/coins/" + cid, {"localization": "false", "tickers": "false", "market_data": "true",
                                  "community_data": "false", "developer_data": "false"})
    if st != 200 or not d:
        send("⚠️ دریافت اطلاعات از CoinGecko ناموفق بود؛ چند دقیقه بعد دوباره تلاش کنید.")
        return
    md = d.get("market_data") or {}

    def usd(k):
        return (md.get(k) or {}).get("usd")

    m = {"id": cid, "sym": (d.get("symbol") or "").upper(), "name": d.get("name"), "mcap": usd("market_cap"),
         "vol": usd("total_volume"), "circ": md.get("circulating_supply"), "tot": md.get("total_supply"),
         "mx": md.get("max_supply"), "fdv": usd("fully_diluted_valuation"), "rank": d.get("market_cap_rank")}
    df = pp_hourly(m["sym"], 250)
    if df is None:
        send("⚠️ کندل ساعتی این ارز از صرافی‌های Binance/MEXC/OKX/KuCoin دریافت نشد.")
        return
    f = pp_features(df, len(df))
    if not f:
        send("⚠️ تاریخچه‌ی این ارز برای محاسبه کافی نیست (کمتر از ۷۲ ساعت).")
        return
    feeds, _ = analysis_feeds()
    comps = pp_base_components(m, f, datetime.now(timezone.utc)) + pp_extra_components(m["sym"], m, feeds, pp_trending_ids())
    score = pp_total(comps)
    send(pp_block(m, f, comps, score))
    plats = {k: v for k, v in (d.get("platforms") or {}).items() if k and v}
    sec = goplus_check(plats)
    if sec:
        lines, pts, crit, flags = sec_fa(sec)
        send("🛡 امنیت قرارداد (GoPlus):\n" + "\n".join(lines) + ("\n🚩 " + "؛ ".join(flags) if flags else ""))
    if alts:
        send("ℹ️ چند ارز با این نام وجود دارد؛ بالاترین رتبه را بررسی کردم. برای بقیه: " +
             "، ".join("/clues " + a["id"] for a in alts))


def pp_clues(rest):
    if not rest.strip() or rest.strip().lower() == "scan":
        pp_clues_scan()
    else:
        pp_clues_coin(rest.strip())


# ===================== دریافت دستورها =====================
def pp_poll_commands():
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
                raw = PP_BTN.get(raw, raw)
                if raw.startswith("/"):
                    first, _, rest = raw.partition(" ")
                    first = first.split("@")[0]
                    cmd = first.lower()
                    rest = rest.strip()
                    if cmd in ("/start", "/help", "/menu"):
                        pp_send_keyboard(PP_HELP)
                    elif cmd == "/report":
                        report_flag.set()
                    elif cmd == "/status":
                        up = int((time.time() - state["started"]) / 60)
                        send("✅ ربات روشن است\n⏱ " + str(up) + " دقیقه از شروع\n🔎 کوین‌های تاییدشده برای رصد: " +
                             str(state["verified"]) + "\n🚨 هشدارهای کوین ارسال‌شده: " + str(state["alerts"]))
                    elif cmd == "/news":
                        pool.submit(guarded, news_now)
                    elif cmd in ("/analysis", "/tahlil"):
                        pool.submit(guarded, analysis_now)
                    elif cmd == "/pumps":
                        PP_POOL.submit(guarded, pp_pumps_report)
                    elif cmd == "/clues":
                        PP_POOL.submit(guarded, pp_clues, rest)
                    elif cmd == "/coinhelp":
                        send("نام یا نماد ارز را بفرستید (مثلاً pepe یا floki) تا بررسی کامل شود.")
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
