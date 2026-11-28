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
NEWS_MIN_SCORE = 3
NEWS_MAX_AGE_MIN = 120
TRANSLATE_BUDGET = 3000          # حداکثر تعداد حرف ترجمه در روز (سرویس رایگان محدود است)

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
    bot.send(f"⏳ در حال بررسی «{q}» … (حدود ۳۰ ثانیه)")
    cid, alts = resolve(q)
    if not cid:
        bot.send("❌ ارزی پیدا نشد. نماد انگلیسی یا اسم کامل را بنویسید (مثلاً /coin pepe).")
        return
    st, d = cg(f"/coins/{cid}", {"localization": "false", "tickers": "true", "market_data": "true",
                                  "community_data": "true", "developer_data": "true", "sparkline": "false"})
    if st != 200 or not d:
        bot.send("⚠️ دریافت اطلاعات از CoinGecko ناموفق بود (محدودیت درخواست). چند دقیقه بعد دوباره تلاش کنید.")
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
            bot.send_photo(path, f"{d.get('name')} - نمودار ۱ ساله")
        except Exception:
            traceback.print_exc()
    for s in sections:
        bot.send(s)
    if alts:
        bot.send("ℹ️ چند ارز با این نام/نماد وجود دارد (ممکن است جعلی باشند). بالاترین رتبه را بررسی کردم. "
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
        r = requests.get(url, headers=bot.UA, timeout=12)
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
    t = datetime.fromtimestamp(it["ts"], bot.TZ).strftime("%H:%M") if it["ts"] else "—"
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
                bot.send(fmt_news(it))
            if len(fresh) > NEWS_MAX_PER_CYCLE:
                bot.send(f"ℹ️ {len(fresh) - NEWS_MAX_PER_CYCLE} خبر مهم دیگر هم بود. برای دیدن همه‌ی مهم‌ترین‌های ۱۲ ساعت اخیر /news را بفرستید.")
            if len(news_seen) > 20000:
                news_seen.clear()
        except Exception:
            traceback.print_exc()
        time.sleep(NEWS_INTERVAL_MIN * 60)


def news_now():
    bot.send("⏳ در حال جمع‌آوری اخبار …")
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
    bot.send(f"📰 مهم‌ترین اخبار اقتصادی ۱۲ ساعت اخیر\n🌐 {ok} از {n} منبع پاسخ دادند | {len(uniq)} خبر مهم")
    for i in uniq[:8]:
        bot.send(fmt_news(i, translate=False))
    if not uniq:
        bot.send("خبر مهمی پیدا نشد (یا منابع پاسخ ندادند).")


# ===================== هشدار: افزودن اطلاعات ساعتی و دکمه‌ی بررسی =====================
_orig_send = bot.send


def send_hook(text):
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
    return _orig_send(text)


# ===================== دستورها =====================
pool = ThreadPoolExecutor(max_workers=3)

HELP = ("✅ ربات فعال است\n"
        "/coin نام_یا_نماد ← بررسی کامل ارز (مثلاً /coin pepe)\n"
        "یا فقط نام ارز را بفرستید (مثلاً pepe)\n"
        "/news ← مهم‌ترین اخبار اقتصادی ۱۲ ساعت اخیر\n"
        "/report ← گزارش فوری BTC و ETH\n"
        "/status ← وضعیت ربات")


def guarded(fn, *a):
    try:
        fn(*a)
    except Exception:
        traceback.print_exc()
        bot.send("⚠️ خطایی رخ داد؛ کمی بعد دوباره تلاش کنید.")


def poll_commands_ext():
    offset = None
    r = bot.tg("getUpdates", data={"offset": -1, "timeout": 0})
    try:
        if r and r.get("result"):
            offset = r["result"][-1]["update_id"] + 1
    except Exception:
        pass
    while True:
        try:
            r = bot.tg("getUpdates", data={"offset": offset or 0, "timeout": 25})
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
                if bot.CHAT_ID and cid != bot.CHAT_ID:
                    continue
                if not bot.state["chat_id"]:
                    bot.state["chat_id"] = cid
                if raw.startswith("/"):
                    first, _, rest = raw.partition(" ")
                    first = first.split("@")[0]
                    cmd = first.lower()
                    rest = rest.strip()
                    if cmd in ("/start", "/help"):
                        bot.send(HELP)
                    elif cmd == "/report":
                        bot.report_flag.set()
                    elif cmd == "/status":
                        up = int((time.time() - bot.state["started"]) / 60)
                        bot.send(f"✅ ربات روشن است\n⏱ {up} دقیقه از شروع\n🔎 کوین‌های تاییدشده برای رصد: "
                                 f"{bot.state['verified']}\n🚨 هشدارهای کوین ارسال‌شده: {bot.state['alerts']}")
                    elif cmd == "/news":
                        pool.submit(guarded, news_now)
                    elif cmd == "/coin":
                        if rest:
                            pool.submit(guarded, research, rest)
                        else:
                            bot.send("نام یا نماد ارز را بنویسید. مثال: /coin pepe")
                    elif cmd.startswith("/coin_") and len(first) > 6:
                        pool.submit(guarded, research, first[6:])
                elif re.fullmatch(r"[A-Za-z0-9._\- ]{2,30}", raw):
                    pool.submit(guarded, research, raw)
        except Exception:
            traceback.print_exc()
            time.sleep(5)


if __name__ == "__main__":
    bot.check_coin = check_coin_v2
    bot.send = send_hook
    bot.poll_commands = poll_commands_ext
    threading.Thread(target=news_loop, daemon=True).start()
    bot.main()
