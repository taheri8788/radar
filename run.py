# -*- coding: utf-8 -*-
"""
run.py  (کنار bot.py قرار می‌گیرد؛ bot.py دست‌نخورده می‌ماند)
۱) فیلتر ساعتی: خرید ۱ ساعت اخیر حداقل ۹ برابر ساعت قبلش
۲) دستور /coin : تاریخچه، پروژه و ارزندگی هر ارز
۳) اخبار مهم اقتصادی (کریپتو، طلا، نفت، دلار، ژئوپلیتیک)
"""
import re, time, calendar, threading, traceback, html as htmllib
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import requests
import feedparser
import bot
import matplotlib.pyplot as plt

# ===================== تنظیمات =====================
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
    today = datetime.now(bot.TZ).date()
    if _tr["day"] != today:
        _tr["day"], _tr["used"] = today, 0
    if _tr["used"] + len(text) > TRANSLATE_BUDGET:
        return None
    _tr["used"] += len(text)
    # ۱) ترجمه‌ی رایگان گوگل (بدون کلید)
    st, d = bot.http_json("https://translate.googleapis.com/translate_a/single",
                          {"client": "gtx", "sl": "en", "tl": "fa", "dt": "t", "q": text[:900]})
    try:
        if st == 200 and d:
            t = "".join(seg[0] for seg in d[0] if seg and seg[0])
            if t.strip():
                return t
    except Exception:
        pass
    # ۲) پشتیبان: MyMemory
    st, d = bot.http_json("https://api.mymemory.translated.net/get", {"q": text[:480], "langpair": "en|fa"})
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


def check_coin_v2(c):
    base = c["base"]
    rows, src = bot.get_klines(base, "1m", 140)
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

    window = [r for r in closed if r[0] >= now - (bot.WINDOW_MIN + 1) * 60_000]
    best = None
    for i in range(1, len(window)):
        prev, cur = window[i - 1], window[i]
        if cur[0] - prev[0] != 60_000:
            continue
        if (base, cur[0]) in bot.seen_candles:
            continue
        pv, cv = prev[5], cur[5]
        if pv < bot.MIN_PREV_VOL_USD or cv < pv * bot.VOL_MULT:
            continue
        o, h, l, cl = cur[1], cur[2], cur[3], cur[4]
        if cl <= o:
            continue
        buy, exact = _buy_of(cur)
        if buy < bot.MIN_BUY_USD or buy / cv < bot.MIN_BUY_RATIO:
            continue
        pump = (cl - o) / o * 100
        if pump > bot.MAX_CANDLE_PUMP_PCT:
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
        st, d = bot.http_json(CG + path, params, timeout=25)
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
    for cid, c in list(bot.candidates.items()):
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
            st, d = bot.http_json(f"https://api.gopluslabs.io/api/v1/token_security/{CHAIN_IDS[plat]}",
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
        ln.append(f"💻 {
