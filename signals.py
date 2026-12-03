# -*- coding: utf-8 -*-
"""
signals.py : افزونه‌ی «سیگنال معتبرتر»
۱) هر هشدار کوین قبل از ارسال درجه می‌گیرد (A / B / C): تأیید در صرافی دوم، تعداد معامله‌ها، بسته‌شدن نزدیک سقف،
   آرام بودن بیت‌کوین، ترس شدید بازار، امنیت قرارداد، حجم.
۲) هر هشدار پوزیشن (خرید)، نقطه‌ی ورود پیشنهادی، حد ضرر، اهداف فروش پله‌ای و اندازه‌ی معامله دارد.
۳) فقط درجه‌ی MIN_GRADE (پیش‌فرض B) و بالاتر ارسال می‌شود؛ بقیه بی‌صدا ثبت و پیگیری می‌شوند.
۴) نتیجه‌ی همه‌ی هشدارها (۶، ۲۴ و ۴۸ ساعت بعد) ثبت می‌شود و دستور /stats آمار واقعی می‌دهد
   (هر جمعه ۱۰ صبح هم خودکار می‌آید).
"""
import base64, json, os, re, threading, time, traceback
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import requests

SG_PATH = "bot_signals.json"
SG_STORE = {"alerts": [], "last_weekly": "", "trades": []}
SG_READY = threading.Event()
SG_LOCK = threading.Lock()
SG_SHA = {"sha": None}
SG_POOL = ThreadPoolExecutor(max_workers=2)
SG_RANK = {"A": 3, "B": 2, "C": 1}
SG_MIN_GRADE = (os.environ.get("MIN_GRADE", "B") or "B").strip().upper()
if SG_MIN_GRADE not in SG_RANK:
    SG_MIN_GRADE = "B"
SG_TARGET = 0.07
SG_FG = {"t": 0.0, "v": None}
SG_W = {"multi_ex": 2, "trades": 2, "close_high": 1, "btc_calm": 2, "fear_ok": 1, "sec_ok": 2, "liq": 1}
SG_NAMES = {"multi_ex": "تأیید در صرافی دوم", "trades": "افزایش تعداد معامله‌ها (نه یک خرید بزرگ)",
            "close_high": "بسته‌شدن نزدیک سقف کندل", "btc_calm": "بیت‌کوین آرام است",
            "fear_ok": "بازار در ترس شدید نیست", "sec_ok": "امنیت قرارداد", "liq": "حجم ۲۴ ساعته بالای ۵۰۰ هزار دلار"}


# ===================== ذخیره‌ی ماندگار =====================
def sg_cfg():
    token = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    return token, os.environ.get("GITHUB_REPOSITORY", "").strip()


def sg_headers(token):
    return {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json", "User-Agent": "radar-bot"}


def sg_load():
    token, repo = sg_cfg()
    data = {}
    try:
        if token and repo:
            r = requests.get("https://api.github.com/repos/" + repo + "/contents/" + SG_PATH,
                             headers=sg_headers(token), timeout=20)
            if r.status_code == 200:
                j = r.json()
                SG_SHA["sha"] = j.get("sha")
                data = json.loads(base64.b64decode(j["content"]).decode("utf-8"))
            elif r.status_code != 404:
                print("signals load error", r.status_code, flush=True)
        elif os.path.exists(SG_PATH):
            data = json.loads(open(SG_PATH, encoding="utf-8").read())
    except Exception:
        traceback.print_exc()
    with SG_LOCK:
        SG_STORE["alerts"] = list(data.get("alerts", []))
        SG_STORE["last_weekly"] = data.get("last_weekly", "")
        SG_STORE["trades"] = list(data.get("trades", []))
    SG_READY.set()


def sg_save():
    with SG_LOCK:
        cutoff = time.time() - 60 * 86400
        SG_STORE["alerts"] = [a for a in SG_STORE["alerts"] if a.get("ts", 0) >= cutoff][-600:]
        SG_STORE["trades"] = [a for a in SG_STORE.get("trades", []) if a.get("ts", 0) >= cutoff][-300:]
        payload = json.dumps(SG_STORE, ensure_ascii=False, indent=1)
        token, repo = sg_cfg()
        try:
            if not (token and repo):
                open(SG_PATH, "w", encoding="utf-8").write(payload)
                return
            url = "https://api.github.com/repos/" + repo + "/contents/" + SG_PATH
            for attempt in range(3):
                body = {"message": "signals log", "content": base64.b64encode(payload.encode("utf-8")).decode("ascii")}
                if SG_SHA["sha"]:
                    body["sha"] = SG_SHA["sha"]
                r = requests.put(url, headers=sg_headers(token), json=body, timeout=25)
                if r.status_code in (200, 201):
                    SG_SHA["sha"] = r.json()["content"]["sha"]
                    return
                if r.status_code in (409, 422):
                    g2 = requests.get(url, headers=sg_headers(token), timeout=20)
                    SG_SHA["sha"] = g2.json().get("sha") if g2.status_code == 200 else None
                    continue
                print("signals save error", r.status_code, r.text[:150], flush=True)
                return
        except Exception:
            traceback.print_exc()

      # ===================== بررسی‌های اعتبار هشدار =====================
def sg_parse(text):
    m = re.search(r"\(([^()\n]+)\)\n📉", text)
    pr = re.search(r"قیمت: ([0-9.eE+\-]+)\$", text)
    if not (m and pr):
        return None
    mid = re.search(r"coingecko\.com/en/coins/([^\s]+)", text)
    nm = re.search(r"💎 (.+) \(", text)
    v24 = re.search(r"حجم ۲۴س: \$([0-9,]+)", text)
    return {"sym": m.group(1).upper(), "id": mid.group(1) if mid else "", "name": nm.group(1) if nm else m.group(1),
            "price": float(pr.group(1)), "vol24": float(v24.group(1).replace(",", "")) if v24 else None}


def sg_confirm_other(sym, used_src):
    """True = در صرافی دیگر هم جهش حجم دیده شد. False = دیده نشد. None = در صرافی دیگری لیست نیست."""
    found = confirmed = False
    for name, fn in SOURCES.items():
        if name == used_src or src_down.get(name, 0) > time.time():
            continue
        try:
            rows = fn(sym, "1m", 40)
        except Exception:
            rows = None
        if not rows:
            continue
        found = True
        cl = [r for r in rows if r[7]][-30:]
        for i in range(1, len(cl)):
            if cl[i - 1][5] >= 20 and cl[i][5] >= 6 * cl[i - 1][5] and cl[i][4] > cl[i][1]:
                confirmed = True
                break
        if confirmed:
            break
    return confirmed if found else None


def sg_binance_trades(sym, spike_ts):
    st, d = http_json("https://data-api.binance.vision/api/v3/klines",
                      {"symbol": sym + "USDT", "interval": "1m", "limit": 40})
    if st != 200 or not isinstance(d, list) or len(d) < 15:
        return None
    idx = next((i for i, x in enumerate(d) if int(x[0]) == int(spike_ts)), None)
    if idx is None or idx < 10:
        return None
    tr = [int(x[8]) for x in d]
    base = float(np.mean(tr[idx - 10:idx]))
    taker = float(d[idx][10]) / max(float(d[idx][7]), 1e-9)
    return bool(tr[idx] >= 3 * max(base, 1) and taker >= 0.6)


def sg_btc_calm():
    rows, _ = get_klines("BTC", "1h", 3, MAJOR_ORDER)
    if not rows or len(rows) < 2:
        return None, None
    chg = rows[-1][4] / rows[-2][4] - 1
    return chg >= -0.015, chg


def sg_fear():
    if time.time() - SG_FG["t"] > 600:
        try:
            fg = fear_greed()
            SG_FG["v"] = fg[0] if fg else None
        except Exception:
            SG_FG["v"] = None
        SG_FG["t"] = time.time()
    return SG_FG["v"]


def sg_security(cid):
    """(ok, کریتیکال؟, پرچم‌ها) ؛ ok=None یعنی قرارداد EVM پیدا نشد."""
    if not cid:
        return None, False, []
    st, d = cg("/coins/" + cid, {"localization": "false", "tickers": "false", "market_data": "false",
                                  "community_data": "false", "developer_data": "false"})
    if st != 200 or not d:
        return None, False, []
    plats = {k: v for k, v in (d.get("platforms") or {}).items() if k and v}
    sec = goplus_check(plats)
    if not sec:
        return None, False, []
    lines, pts, crit, flags = sec_fa(sec)
    return (not crit and pts >= 8), crit, flags


def sg_evaluate(info):
    sym = info["sym"]
    flags = {k: None for k in SG_W}
    rows, src = get_klines(sym, "1m", 60)
    closed = [r for r in (rows or []) if r[7]][-30:]
    spike = None
    for i in range(1, len(closed)):
        p, c = closed[i - 1], closed[i]
        if c[4] > c[1] and p[5] > 0:
            ratio = c[5] / p[5]
            if spike is None or ratio > spike[0]:
                spike = (ratio, c)
    if spike is None and closed:
        spike = (0.0, closed[-1])
    candle = spike[1] if spike else None
    if candle and candle[2] > candle[3]:
        flags["close_high"] = bool((candle[4] - candle[3]) / (candle[2] - candle[3]) >= 0.7)
    flags["multi_ex"] = sg_confirm_other(sym, coin_src.get(sym) or src)
    if candle:
        flags["trades"] = sg_binance_trades(sym, candle[0])
    calm, btc_chg = sg_btc_calm()
    flags["btc_calm"] = calm
    fgv = sg_fear()
    flags["fear_ok"] = None if fgv is None else bool(fgv >= 20)
    sec_ok, crit, sec_flags = sg_security(info.get("id"))
    flags["sec_ok"] = sec_ok
    if info.get("vol24") is not None:
        flags["liq"] = bool(info["vol24"] >= 500000)
    earned = sum(SG_W[k] for k, v in flags.items() if v is True)
    avail = sum(SG_W[k] for k, v in flags.items() if v is not None)
    ratio = earned / avail if avail else 0.0
    grade = "A" if ratio >= 0.75 else "B" if ratio >= 0.5 else "C"
    if grade == "A" and (flags["btc_calm"] is False or avail < 5):
        grade = "B"
    inv = (candle[3] * 0.99) if candle else info["price"] * 0.95
    pull = (candle[1] + 0.5 * (candle[4] - candle[1])) if candle else info["price"] * 0.97
    pull = min(pull, info["price"])
    return {"flags": flags, "grade": grade, "score": ratio, "crit": crit, "sec_flags": sec_flags,
            "inv": inv, "pull": pull, "btc_chg": btc_chg, "fear": fgv}


def sg_block(info, ev):
    ok = [SG_NAMES[k] for k, v in ev["flags"].items() if v is True]
    bad = [SG_NAMES[k] for k, v in ev["flags"].items() if v is False]
    unk = [SG_NAMES[k] for k, v in ev["flags"].items() if v is None]
    price = info["price"]
    pull = ev["pull"]
    risk = (pull - ev["inv"]) / pull * 100 if pull else 0
    size = min(100.0, 100.0 / risk) if risk > 0 else 0
    L = ["🏅 درجه‌ی سیگنال: " + ev["grade"] + " (امتیاز " + format(ev["score"] * 100, ".0f") + "٪)"]
    if ok:
        L.append("  ✅ " + "، ".join(ok))
    if bad:
        L.append("  ❌ " + "، ".join(bad))
    if unk:
        L.append("  ➖ نامشخص: " + "، ".join(unk))
    L.append("")
    L.append("📈 پوزیشن پیشنهادی: خرید (Long)")
    L.append("📍 نقطه‌ی ورود: ترجیحاً در برگشت به " + price_s(pull) + " (میانه‌ی کندل پامپ). ورود فوری در " + price_s(price) +
             " ریسک بیشتری دارد. اگر قیمت بدون برگشت بالا رفت، دنبالش نکنید.")
    L.append("🛑 حد ضرر: زیر " + price_s(ev["inv"]) + " (ریسک از ورود پیشنهادی ≈ " + format(risk, ".0f") + "٪)")
    L.append("🎯 فروش پله‌ای: نصف در +۷٪ ← " + price_s(pull * 1.07) + " | بقیه در +۱۵٪ ← " + price_s(pull * 1.15))
    L.append("💰 مدیریت سرمایه: با ریسک ۱٪ از کل سرمایه، اندازه‌ی معامله ≈ " + format(size, ".0f") + "٪ سرمایه (بدون اهرم)")
    L.append("⏱ اگر ظرف ۶ ساعت حتی +۳٪ هم نرفت، سیگنال ضعیف است.")
    return "\n".join(L) + "\n"


def sg_process(text):
    """متن نهایی را برمی‌گرداند؛ None یعنی این هشدار فرستاده نشود."""
    info = sg_parse(text)
    if not info:
        return text
    ev = sg_evaluate(info)
    rec = {"sym": info["sym"], "id": info["id"], "name": info["name"], "price": info["price"], "ts": time.time(),
           "grade": ev["grade"], "score": ev["score"], "inv": ev["inv"], "flags": ev["flags"], "sent": True,
           "t_hit": None, "s_hit": None, "r6": None, "r24": None, "r48": None, "max_gain": None, "max_dd": None,
           "final": False}
    send_it = True
    if ev["crit"]:
        send_it = False
        rec["rejected"] = "security"
    elif SG_RANK[ev["grade"]] < SG_RANK[SG_MIN_GRADE]:
        send_it = False
    rec["sent"] = send_it
    SG_READY.wait(30)
    with SG_LOCK:
        SG_STORE["alerts"].append(rec)
    threading.Thread(target=sg_save, daemon=True).start()
    if not send_it:
        print("signal suppressed:", info["sym"], ev["grade"], "crit" if ev["crit"] else "", flush=True)
        return None
    return text.replace("🔗 https", sg_block(info, ev) + "🔗 https", 1)

# ===================== پیگیری نتیجه‌ی هشدارها =====================
def sg_update_one(a):
    sym = a["sym"]
    elapsed = time.time() - a["ts"]
    if elapsed < 3600 * 1.2:
        return False
    hours = int(elapsed / 3600) + 3
    coin_nosrc.pop(sym, None)
    rows, _ = get_klines(sym, "1h", max(4, min(hours, 80)), ALT_ORDER)
    if not rows:
        return False
    price = a["price"]
    t_hit = s_hit = None
    r6 = r24 = r48 = None
    mg, md = 0.0, 0.0
    for r in rows:
        if r[0] < a["ts"] * 1000:
            continue
        t_end = (r[0] / 1000.0 + 3600 - a["ts"]) / 3600.0
        if t_end > 48.5:
            break
        hi, lo, cl = float(r[2]), float(r[3]), float(r[4])
        mg = max(mg, hi / price - 1)
        md = min(md, lo / price - 1)
        if t_hit is None and hi >= price * (1 + SG_TARGET):
            t_hit = t_end
        if s_hit is None and lo <= a["inv"]:
            s_hit = t_end
        if r6 is None and t_end >= 6:
            r6 = cl / price - 1
        if r24 is None and t_end >= 24:
            r24 = cl / price - 1
        if r48 is None and t_end >= 48:
            r48 = cl / price - 1
    a.update({"t_hit": t_hit, "s_hit": s_hit, "r6": r6, "r24": r24, "r48": r48, "max_gain": mg, "max_dd": md})
    if elapsed >= 49 * 3600:
        a["final"] = True
    return True


def sg_update_all():
    with SG_LOCK:
        todo = [a for a in SG_STORE["alerts"] if not a.get("final") and time.time() - a["ts"] >= 3600 * 1.2]
    changed = False
    for a in todo:
        try:
            if sg_update_one(a):
                changed = True
        except Exception:
            traceback.print_exc()
    if changed:
        sg_save()


def sg_win(a, H):
    t, s = a.get("t_hit"), a.get("s_hit")
    return t is not None and t <= H and (s is None or t < s)


def sg_stopped(a, H):
    t, s = a.get("t_hit"), a.get("s_hit")
    return s is not None and s <= H and (t is None or s <= t)


def sg_median(vals):
    vals = [x for x in vals if x is not None]
    return float(np.median(vals)) if vals else None


def sg_fmt_pct(x):
    return "نامشخص" if x is None else format(x * 100, "+.1f") + "%"


def sg_stats_text(H=24):
    now = time.time()
    with SG_LOCK:
        al = [a for a in SG_STORE["alerts"] if now - a["ts"] >= H * 3600 and a.get("max_gain") is not None]
        total_all = len(SG_STORE["alerts"])
    if not al:
        return ("📈 آمار نتیجه‌ی هشدارها\nهنوز هشداری نیست که " + str(H) + " ساعت از آن گذشته باشد "
                "(ثبت‌شده تا الان: " + str(total_all) + "). بعد از چند روز دوباره /stats بزنید.")
    sent_n = sum(1 for a in al if a.get("sent"))
    L = ["📈 آمار واقعی نتیجه‌ی هشدارها (افق " + str(H) + " ساعت)",
         "هشدارهای بررسی‌شده: " + str(len(al)) + " (ارسال‌شده " + str(sent_n) + " | بی‌صدا " + str(len(al) - sent_n) + ")",
         "«موفق» یعنی قیمت قبل از رسیدن به نقطه‌ی ابطال، به +۷٪ رسیده است.\n"]
    for gr in ("A", "B", "C"):
        g = [a for a in al if a.get("grade") == gr]
        if not g:
            continue
        wins = sum(1 for a in g if sg_win(a, H))
        stops = sum(1 for a in g if sg_stopped(a, H))
        label = "ارسال‌شده" if SG_RANK[gr] >= SG_RANK[SG_MIN_GRADE] else "بی‌صدا (ارسال نشد)"
        L.append("درجه " + gr + " (" + label + "): " + str(len(g)) + " هشدار")
        L.append("  • موفق: " + format(wins / len(g) * 100, ".0f") + "٪ | ابطال‌شده: " + format(stops / len(g) * 100, ".0f") + "٪")
        L.append("  • میانه‌ی بازده بعد از ۲۴ ساعت: " + sg_fmt_pct(sg_median([a.get("r24") for a in g])))
        L.append("  • میانگین بیشترین رشد: " + sg_fmt_pct(float(np.mean([a["max_gain"] for a in g]))) +
                 " | میانگین بیشترین افت: " + sg_fmt_pct(float(np.mean([a["max_dd"] for a in g]))))
    L.append("\n🔬 کدام بررسی واقعاً فرق می‌گذارد؟ (نرخ موفقیت وقتی ✅ بود / وقتی ❌ بود)")
    shown = 0
    for k, nm in SG_NAMES.items():
        yes = [a for a in al if (a.get("flags") or {}).get(k) is True]
        no = [a for a in al if (a.get("flags") or {}).get(k) is False]
        if len(yes) >= 3 and len(no) >= 3:
            L.append("• " + nm + ": ✅ " + format(sum(1 for a in yes if sg_win(a, H)) / len(yes) * 100, ".0f") + "٪ (" + str(len(yes)) +
                     ") | ❌ " + format(sum(1 for a in no if sg_win(a, H)) / len(no) * 100, ".0f") + "٪ (" + str(len(no)) + ")")
            shown += 1
    if not shown:
        L.append("هنوز نمونه‌ی کافی نیست (برای هر بررسی حداقل ۳ هشدار ✅ و ۳ هشدار ❌ لازم است).")
    L.append("\n⚠️ تا حدود ۳۰ هشدار بررسی‌شده به این درصدها اعتماد نکنید. نتیجه با کندل ساعتی و تقریبی اندازه‌گیری می‌شود. "
             "توصیه‌ی مالی نیست.")
    return "\n".join(L)


def sg_send_stats():
    send(sg_stats_text(24))
    now = time.time()
    with SG_LOCK:
        has48 = any(now - a["ts"] >= 48 * 3600 and a.get("max_gain") is not None for a in SG_STORE["alerts"])
    if has48:
        send(sg_stats_text(48))


def sg_loop():
    SG_READY.wait(120)
    last_upd = 0.0
    while True:
        try:
            now = datetime.now(TZ)
            if time.time() - last_upd > 1200:
                last_upd = time.time()
                sg_update_all()
            today = now.strftime("%Y-%m-%d")
            if now.weekday() == 4 and now.hour == 10 and now.minute < 30 and SG_STORE.get("last_weekly") != today:
                SG_STORE["last_weekly"] = today
                sg_save()
                sg_send_stats()
        except Exception:
            traceback.print_exc()
        time.sleep(30)


# ===================== دستور /stats =====================
def sg_handle_update(u):
    m = u.get("message") or {}
    text = (m.get("text") or "").strip().lower().split("@")[0]
    if text != "/stats":
        return
    cid = str(m.get("chat", {}).get("id", ""))
    allowed = CHAT_ID or str((state or {}).get("chat_id") or "")
    if allowed and cid != str(allowed):
        return
    if time.time() - m.get("date", 0) > 180:
        return
    SG_POOL.submit(guarded, sg_send_stats)


def install(g):
    send0 = g["send"]

    def send_sg(text):
        if text.startswith("🚨 هشدار حجم غیرعادی"):
            try:
                new = sg_process(text)
            except Exception:
                traceback.print_exc()
                new = text
            if new is None:
                return None
            text = new
        return send0(text)

    g["send"] = send_sg
    tg0 = g["tg"]

    def tg_sg(method, **kw):
        r = tg0(method, **kw)
        if method == "getUpdates":
            try:
                if r and r.get("ok"):
                    for u in r.get("result", []):
                        sg_handle_update(u)
            except Exception:
                traceback.print_exc()
        return r

    g["tg"] = tg_sg
    globals().update({k: v for k, v in g.items() if not k.startswith("__") and not k.startswith("sg_")})
    threading.Thread(target=sg_load, daemon=True).start()
    threading.Thread(target=sg_loop, daemon=True).start()
    g["log"]("افزونه‌ی سیگنال معتبرتر فعال شد؛ حداقل درجه‌ی ارسال: " + SG_MIN_GRADE)
