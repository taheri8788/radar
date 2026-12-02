# -*- coding: utf-8 -*-
"""
more.py : افزونه‌ی گزارش صبحگاهی + متن ساده‌تر برای /analysis
۱) هر هشدار «حجم غیرعادی» ثبت می‌شود (در یک فایل در خود ریپو تا با ری‌استارت پاک نشود).
۲) ساعت ۹ صبح (تهران) ارزهایی که از ۹ صبح پریروز تا ۹ امروز (۴۸ ساعت) معرفی شده‌اند و تا الان بیش از ۷٪ رشد کرده‌اند در یک پیام می‌آیند.
   دستور /alerts همین گزارش را برای ۴۸ ساعت اخیر همان لحظه می‌دهد.
۳) متن /analysis ساده و خوانا شده است.
"""
import base64, json, os, re, threading, time, traceback
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import requests

MD_PATH = "bot_alerts.json"
MD_MIN_GAIN = 0.07
MD_WINDOW_H = 48          # بازه‌ی هشدارها (ساعت)
MD_STORE = {"alerts": [], "last_report": ""}
MD_READY = threading.Event()
MD_LOCK = threading.Lock()
MD_SHA = {"sha": None}
MD_POOL = ThreadPoolExecutor(max_workers=2)


# ===================== ذخیره‌ی ماندگار (GitHub API) =====================
def md_cfg():
    token = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    return token, repo


def md_headers(token):
    return {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json", "User-Agent": "radar-bot"}


def md_load():
    token, repo = md_cfg()
    data = {}
    try:
        if token and repo:
            r = requests.get("https://api.github.com/repos/" + repo + "/contents/" + MD_PATH,
                             headers=md_headers(token), timeout=20)
            if r.status_code == 200:
                j = r.json()
                MD_SHA["sha"] = j.get("sha")
                data = json.loads(base64.b64decode(j["content"]).decode("utf-8"))
            elif r.status_code != 404:
                print("alerts load error", r.status_code, flush=True)
        elif os.path.exists(MD_PATH):
            data = json.loads(open(MD_PATH, encoding="utf-8").read())
    except Exception:
        traceback.print_exc()
    with MD_LOCK:
        MD_STORE["alerts"] = list(data.get("alerts", []))
        MD_STORE["last_report"] = data.get("last_report", "")
    MD_READY.set()


def md_save():
    with MD_LOCK:
        cutoff = time.time() - 5 * 86400
        MD_STORE["alerts"] = [a for a in MD_STORE["alerts"] if a.get("ts", 0) >= cutoff]
        payload = json.dumps(MD_STORE, ensure_ascii=False, indent=1)
        token, repo = md_cfg()
        try:
            if not (token and repo):
                open(MD_PATH, "w", encoding="utf-8").write(payload)
                return
            url = "https://api.github.com/repos/" + repo + "/contents/" + MD_PATH
            for attempt in range(3):
                body = {"message": "alerts log", "content": base64.b64encode(payload.encode("utf-8")).decode("ascii")}
                if MD_SHA["sha"]:
                    body["sha"] = MD_SHA["sha"]
                r = requests.put(url, headers=md_headers(token), json=body, timeout=25)
                if r.status_code in (200, 201):
                    MD_SHA["sha"] = r.json()["content"]["sha"]
                    return
                if r.status_code in (409, 422):
                    g2 = requests.get(url, headers=md_headers(token), timeout=20)
                    MD_SHA["sha"] = g2.json().get("sha") if g2.status_code == 200 else None
                    continue
                print("alerts save error", r.status_code, r.text[:150], flush=True)
                return
        except Exception:
            traceback.print_exc()


def md_record(text):
    m = re.search(r"\(([^()\n]+)\)\n📉", text)
    pr = re.search(r"قیمت: ([0-9.eE+\-]+)\$", text)
    if not (m and pr):
        return
    mid = re.search(r"coingecko\.com/en/coins/([^\s]+)", text)
    nm = re.search(r"💎 (.+) \(", text)
    rec = {"sym": m.group(1).upper(), "id": mid.group(1) if mid else "", "name": nm.group(1) if nm else m.group(1),
           "price": float(pr.group(1)), "ts": time.time()}
    MD_READY.wait(30)
    with MD_LOCK:
        MD_STORE["alerts"].append(rec)
    threading.Thread(target=md_save, daemon=True).start()


# ===================== گزارش ساعت ۹ صبح =====================
def md_prices(a):
    sym = a["sym"]
    hours = int((time.time() - a["ts"]) / 3600) + 3
    coin_nosrc.pop(sym, None)
    rows, _ = get_klines(sym, "1h", max(4, min(hours, 80)), ALT_ORDER)
    cur = peak = None
    if rows:
        cur = float(rows[-1][4])
        cand = [float(r[2]) for r in rows if r[0] >= (a["ts"] - 3600) * 1000]
        peak = max(cand) if cand else cur
    if cur is None and a.get("id"):
        st, d = cg("/simple/price", {"ids": a["id"], "vs_currencies": "usd"})
        try:
            cur = float(d[a["id"]]["usd"])
            peak = cur
        except Exception:
            pass
    return cur, peak


def md_day_label(ts, end_ts):
    dt = datetime.fromtimestamp(ts, TZ)
    ref = datetime.fromtimestamp(end_ts - 1, TZ)
    days = (ref.date() - dt.date()).days
    word = "امروز" if days <= 0 else "دیروز" if days == 1 else "پریروز"
    return word + " " + dt.strftime("%H:%M")


def md_report(end_ts, manual=False):
    start_ts = end_ts - MD_WINDOW_H * 3600
    with MD_LOCK:
        alerts = [a for a in MD_STORE["alerts"] if start_ts <= a["ts"] < end_ts]
    first = {}
    for a in sorted(alerts, key=lambda x: x["ts"]):
        first.setdefault(a["sym"], a)
    coins = list(first.values())
    window = "۴۸ ساعت اخیر" if manual else "۹ صبح پریروز تا ۹ صبح امروز، یعنی ۴۸ ساعت (به وقت تهران)"
    if not coins:
        send("ℹ️ در بازه‌ی " + window + " ربات ارز تازه‌ای معرفی نکرد.")
        return

    def work(a):
        try:
            cur, peak = md_prices(a)
        except Exception:
            cur = peak = None
        return a, cur, peak

    with ThreadPoolExecutor(max_workers=4) as ex:
        res = list(ex.map(work, coins))
    rows = []
    for a, cur, peak in res:
        if cur is None or not a["price"]:
            continue
        rows.append({"a": a, "cur": cur, "gain": cur / a["price"] - 1,
                     "peak": (max(peak, cur) / a["price"] - 1) if peak else cur / a["price"] - 1})
    if not rows:
        send("⚠️ قیمت فعلی ارزهای معرفی‌شده دریافت نشد؛ بعداً با /alerts دوباره امتحان کنید.")
        return
    winners = sorted([r for r in rows if r["gain"] >= MD_MIN_GAIN], key=lambda r: -r["gain"])
    up = sum(1 for r in rows if r["gain"] > 0)
    down = len(rows) - up
    avg = sum(r["gain"] for r in rows) / len(rows)
    L = []
    if winners:
        L.append("📈 ارزهای معرفی‌شده‌ی ربات که بیش از ۷٪ رشد کردند")
    else:
        L.append("📉 هیچ‌کدام از ارزهای معرفی‌شده‌ی ربات بیش از ۷٪ رشد نکرد")
    L.append("🕘 بازه‌ی هشدارها: " + window)
    L.append("(رشد = تغییر قیمت از لحظه‌ی هشدار تا همین الان)\n")
    for i, r in enumerate(winners, 1):
        a = r["a"]
        L.append(str(i) + ") " + a["sym"] + " (" + str(a["name"]) + ")")
        L.append("   📈 رشد تا الان: " + format(r["gain"] * 100, "+.1f") + "%  (از " + price_s(a["price"]) +
                 " به " + price_s(r["cur"]) + ")")
        L.append("   🔝 بالاترین قیمت بعد از هشدار: " + format(r["peak"] * 100, "+.1f") + "% (تقریبی)")
        L.append("   ⏰ زمان هشدار: " + md_day_label(a["ts"], end_ts) + "\n")
    L.append("📊 جمع‌بندی: از " + str(len(rows)) + " ارز معرفی‌شده، " + str(len(winners)) + " ارز بیش از ۷٪ بالا رفت؛ " +
             str(up) + " ارز بالاتر و " + str(down) + " ارز پایین‌تر از قیمت هشدار است. میانگین تغییر همه: " +
             format(avg * 100, "+.1f") + "%.")
    if not winners:
        best = max(rows, key=lambda r: r["gain"])
        L.append("بهترین عملکرد: " + best["a"]["sym"] + " " + format(best["gain"] * 100, "+.1f") + "%")
    L.append("\n⚠️ این فقط گزارش نتیجه‌ی هشدارهاست و توصیه‌ی خرید نیست.")
    send("\n".join(L))


def md_loop():
    MD_READY.wait(120)
    while True:
        try:
            now = datetime.now(TZ)
            today = now.strftime("%Y-%m-%d")
            if now.hour == 9 and now.minute < 30 and MD_STORE.get("last_report") != today:
                MD_STORE["last_report"] = today
                md_save()
                end = now.replace(hour=9, minute=0, second=0, microsecond=0)
                md_report(end.timestamp(), manual=False)
        except Exception:
            traceback.print_exc()
        time.sleep(30)


# ===================== تحلیل ۳ ساعته با متن ساده =====================
MD_TF = {"15m": "۱۵ دقیقه", "1h": "۱ ساعت", "4h": "۴ ساعت"}


def md_fg_word(v):
    if v < 25:
        return "ترس شدید"
    if v < 45:
        return "ترس"
    if v < 56:
        return "خنثی"
    if v < 75:
        return "طمع"
    return "طمع شدید"


def md_market_text(markets, glob, fg, btc_day):
    coins = [c for c in markets if is_real_coin(c)]
    ch24 = [pc(c, "24h") for c in coins if pc(c, "24h") is not None]
    up = sum(1 for x in ch24 if x > 0)
    med = float(np.median(ch24)) if ch24 else 0.0
    gd = (glob or {}).get("data") or {}
    mcap_chg = gd.get("market_cap_change_percentage_24h_usd")
    mcap = (gd.get("total_market_cap") or {}).get("usd")
    dom = gd.get("market_cap_percentage") or {}
    parts = []
    if ch24:
        parts.append(float(np.clip(med / 3, -1, 1)))
        parts.append((up / len(ch24) - 0.5) * 2)
    if mcap_chg is not None:
        parts.append(float(np.clip(mcap_chg / 3, -1, 1)))
    if btc_day is not None:
        parts.append(float(np.clip(btc_day / 3, -1, 1)))
    score = sum(parts) / len(parts) if parts else 0.0
    if score >= 0.25:
        label = "📈 صعودی"
        why = "بیشتر ارزها در ۲۴ ساعت گذشته بالا رفته‌اند."
    elif score <= -0.25:
        label = "📉 نزولی"
        why = "بیشتر ارزها در ۲۴ ساعت گذشته پایین رفته‌اند."
    else:
        label = "↔️ بدون جهت مشخص"
        why = "بازار نه واضح بالا رفته و نه واضح پایین آمده؛ بیشتر در یک محدوده می‌چرخد."
    srt = sorted([c for c in coins if pc(c, "24h") is not None], key=lambda c: pc(c, "24h"))
    best = "، ".join((c["symbol"].upper() + " " + pct(pc(c, "24h"))) for c in srt[::-1][:3])
    worst = "، ".join((c["symbol"].upper() + " " + pct(pc(c, "24h"))) for c in srt[:3])
    L = ["🌍 وضعیت کلی بازار امروز: " + label, "یعنی: " + why, ""]
    if mcap:
        L.append("• ارزش کل بازار: " + money(mcap) + " (تغییر ۲۴ ساعت: " + pct(mcap_chg) + ")")
    if dom.get("btc"):
        L.append("• سهم بیت‌کوین از کل بازار: " + format(dom.get("btc"), ".0f") + "٪")
    if ch24:
        L.append("• از " + str(len(ch24)) + " ارز برتر: " + str(up) + " تا بالا رفته، " + str(len(ch24) - up) + " تا پایین آمده")
    if btc_day is not None:
        L.append("• بیت‌کوین از ابتدای امروز: " + ("🟩 " if btc_day >= 0 else "🟥 ") + pct(btc_day))
    if fg:
        L.append("• ترس و طمع: " + str(fg[0]) + " از ۱۰۰ → «" + md_fg_word(fg[0]) + "» (۰ = ترس شدید، ۱۰۰ = طمع شدید)")
    if best:
        L.append("• بهترین‌های ۲۴ ساعت: " + best)
        L.append("• بدترین‌های ۲۴ ساعت: " + worst)
    return "\n".join(L), score


def md_verdict(t):
    if t >= 0.5:
        return "📈 احتمال افزایش (قوی)"
    if t >= 0.25:
        return "📈 احتمال افزایش (متوسط)"
    if t <= -0.5:
        return "📉 احتمال کاهش (قوی)"
    if t <= -0.25:
        return "📉 احتمال کاهش (متوسط)"
    return "↔️ بدون جهت مشخص (احتمالاً در همین محدوده)"


def md_coin_block(i, r):
    head = str(i) + ") " + r["sym"] + " (" + str(r["name"]) + ")"
    if not r["ok"]:
        return (head + "\n💵 قیمت: " + price_s(r["price"]) + " | ۲۴ ساعت: " + pct(r["c24"]) +
                "\n⚠️ کندل این ارز از صرافی‌ها دریافت نشد، پس پیش‌بینی ندارد.")
    L = [head,
         "💵 قیمت: " + price_s(r["price"]) + " | ۳ ساعت اخیر: " + pct(r["chg3"]) + " | ۲۴ ساعت: " + pct(r["c24"]),
         "🔮 ۳ ساعت آینده: " + md_verdict(r["total"]),
         "📌 دلایل:"]
    n_ind = r["tp"] + r["tn"] + r["tz"]
    L.append("  • از " + str(n_ind) + " شاخص تکنیکال: " + str(r["tp"]) + " مثبت، " + str(r["tn"]) + " منفی، " +
             str(r["tz"]) + " خنثی")
    if r["tv"]:
        L.append("  • TradingView: " + "، ".join(MD_TF.get(tf, tf) + " «" + TV_FA.get(rec, rec) + "»" for tf, rec in r["tv"]))
    pos, neg, neu = r["news"]
    if pos + neg + neu:
        L.append("  • اخبار ۲۰ سایت: " + str(pos) + " مثبت، " + str(neg) + " منفی، " + str(neu) + " خنثی")
    else:
        L.append("  • اخبار ۲۰ سایت: خبر مهمی درباره‌ی این ارز نبود")
    rsi_v = r["rsi"]
    if rsi_v < 30:
        L.append("  • RSI " + format(rsi_v, ".0f") + ": زیاد فروخته شده و ممکن است برگردد")
    elif rsi_v > 70:
        L.append("  • RSI " + format(rsi_v, ".0f") + ": زیاد خریده شده و ممکن است اصلاح شود")
    vr = r["vol_ratio"]
    if vr is not None and vr >= 1.5:
        L.append("  • حجم معاملات ۳ ساعت اخیر " + format(vr, ".1f") + " برابر معمول است")
    elif vr is not None and vr <= 0.6:
        L.append("  • حجم معاملات کمتر از معمول است (حرکت‌ها کم‌اعتبارترند)")
    if r["pattern"] and "الگوی خاصی نیست" not in r["pattern"]:
        L.append("  • الگوی کندلی: " + r["pattern"])
    L.append("🎯 محدوده‌ی محتمل قیمت: " + price_s(r["lo"]) + " تا " + price_s(r["hi"]))
    L.append("🛡 کف نزدیک: " + price_s(r["sup"]) + " | سقف نزدیک: " + price_s(r["res"]))
    L.append("🕯 ۱۲ ساعت اخیر: " + r["e1h"])
    return "\n".join(L)


def md_analysis_run():
    send("⏳ در حال تهیه‌ی تحلیل ۳ ساعته‌ی ۱۵ ارز برتر + FLOKI … (حدود ۲ تا ۳ دقیقه)")
    markets = get_markets(per_page=100)
    if not markets:
        send("⚠️ دریافت لیست ارزها از CoinGecko ناموفق بود (محدودیت درخواست). چند دقیقه بعد دوباره تلاش کنید.")
        return
    top = [c for c in markets if is_real_coin(c)][:ANALYSIS_TOP_N]
    have = {c["id"] for c in top}
    extra_ids = [x for x in ANALYSIS_EXTRA_IDS if x not in have]
    if extra_ids:
        top += get_markets(ids=extra_ids, per_page=len(extra_ids))
    st, glob = cg("/global")
    fg = fear_greed()
    btc_rows, _ = get_klines("BTC", "1d", 3, MAJOR_ORDER)
    btc_day = (btc_rows[-1][4] / btc_rows[-1][1] - 1) * 100 if btc_rows else None
    mtxt, mscore = md_market_text(markets, glob if st == 200 else None, fg, btc_day)
    feeds, n_sites = analysis_feeds()
    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(lambda c: guarded_value(short_analysis, c, feeds, mscore), top))
    results = [r for r in results if r]
    now = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    send("📊 تحلیل ۳ ساعته‌ی بازار کریپتو\n🕘 " + now + " (تهران) | اخبار " + str(len(feeds)) + " از " + str(n_sites) +
         " سایت خوانده شد\n\n" + mtxt)
    try:
        if make_grid_chart(results, "/tmp/analysis_grid.png"):
            send_photo("/tmp/analysis_grid.png", "نمودار کندل‌استیک ساعتی (۴۸ ساعت اخیر) + خط زرد = میانگین ۲۰ ساعته")
    except Exception:
        traceback.print_exc()
    blocks = [md_coin_block(i, r) for i, r in enumerate(results, 1)]
    for i in range(0, len(blocks), 3):
        send("\n\n━━━━━━━━━━\n\n".join(blocks[i:i + 3]))
    ok = [r for r in results if r["ok"]]
    ups = [r["sym"] for r in ok if r["total"] >= 0.25]
    downs = [r["sym"] for r in ok if r["total"] <= -0.25]
    flat = [r["sym"] for r in ok if -0.25 < r["total"] < 0.25]
    strongest = max(ok, key=lambda r: abs(r["total"])) if ok else None
    S = ["📌 خلاصه‌ی ۳ ساعت آینده",
         "📈 احتمال افزایش: " + ("، ".join(ups) or "—"),
         "📉 احتمال کاهش: " + ("، ".join(downs) or "—"),
         "↔️ بدون جهت مشخص: " + ("، ".join(flat) or "—")]
    if strongest:
        S.append("⭐ واضح‌ترین سیگنال: " + strongest["sym"] + " (" + md_verdict(strongest["total"]) + ")")
    S += ["",
          "📖 راهنمای کلمه‌ها:",
          "• شاخص تکنیکال: محاسبه‌ی ریاضی روی قیمت و حجم گذشته",
          "• RSI: عدد ۰ تا ۱۰۰؛ زیر ۳۰ یعنی زیاد فروخته شده، بالای ۷۰ یعنی زیاد خریده شده",
          "• کف و سقف نزدیک: قیمت‌هایی که ۱۲ ساعت اخیر چند بار به آن خورده",
          "• TradingView: نظر خودکار یک سایت معروف تحلیل (خرید، فروش یا خنثی)",
          "",
          "⚠️ این‌ها احتمال‌اند، نه قطعی؛ توصیه‌ی مالی نیستند."]
    send("\n".join(S))


# ===================== دریافت دستور /alerts =====================
def md_handle_update(u):
    m = u.get("message") or {}
    text = (m.get("text") or "").strip().lower().split("@")[0]
    if text != "/alerts":
        return
    cid = str(m.get("chat", {}).get("id", ""))
    allowed = CHAT_ID or str((state or {}).get("chat_id") or "")
    if allowed and cid != str(allowed):
        return
    if time.time() - m.get("date", 0) > 180:
        return
    MD_POOL.submit(guarded, md_report, time.time(), True)


def install(g):
    send0 = g["send"]

    def send_md(text):
        try:
            if text.startswith("🚨 هشدار حجم غیرعادی"):
                md_record(text)
        except Exception:
            traceback.print_exc()
        return send0(text)

    g["send"] = send_md
    tg0 = g["tg"]

    def tg_md(method, **kw):
        r = tg0(method, **kw)
        if method == "getUpdates":
            try:
                if r and r.get("ok"):
                    for u in r.get("result", []):
                        md_handle_update(u)
            except Exception:
                traceback.print_exc()
        return r

    g["tg"] = tg_md
    g["_analysis_run"] = md_analysis_run
    globals().update({k: v for k, v in g.items() if not k.startswith("__") and not k.startswith("md_")})
    threading.Thread(target=md_load, daemon=True).start()
    threading.Thread(target=md_loop, daemon=True).start()
    g["log"]("افزونه‌ی گزارش صبحگاهی و متن ساده‌ی تحلیل فعال شد")
