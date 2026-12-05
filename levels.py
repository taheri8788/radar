# -*- coding: utf-8 -*-
"""
levels.py : ثبت دستی «خوشه‌های لیکوئید شدن» (مثلاً از نقشه‌ی CoinGlass) و استفاده از آن‌ها در پلن ورود و خروج
دستور:  /levels BTC 98k 95.5k 91000 88k     ← ثبت (بالاتر از قیمت = خوشه‌ی بالا، پایین‌تر = خوشه‌ی پایین)
        /levels                              ← دیدن ثبت‌شده‌ها
        /levels BTC clear                    ← پاک کردن یک ارز  |  /levels clear ← پاک کردن همه
اعتبار هر ثبت: LEVELS_MAX_H ساعت (پیش‌فرض ۴۸).
این خوشه‌ها در این‌ها اعمال می‌شود: /signal و سیگنال خودکار، /report و گزارش ۹ صبح، هشدار کوین‌ها، و /analysis.
"""
import base64, json, os, re, threading, time, traceback
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import requests

LV_PATH = "bot_levels.json"
LV_STORE = {"levels": {}}
LV_READY = threading.Event()
LV_LOCK = threading.Lock()
LV_SHA = {"sha": None}
LV_POOL = ThreadPoolExecutor(max_workers=2)
LV_MODS = {}
LV_BTN = "🧲 خوشه‌های لیکوئید"
try:
    LV_MAX_H = float(os.environ.get("LEVELS_MAX_H", "48") or 48)
except Exception:
    LV_MAX_H = 48.0
LV_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫", "01234567890123456789.")


# ===================== ذخیره‌ی ماندگار =====================
def lv_cfg():
    token = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    return token, os.environ.get("GITHUB_REPOSITORY", "").strip()


def lv_headers(token):
    return {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json", "User-Agent": "radar-bot"}


def lv_load():
    token, repo = lv_cfg()
    data = {}
    try:
        if token and repo:
            r = requests.get("https://api.github.com/repos/" + repo + "/contents/" + LV_PATH,
                             headers=lv_headers(token), timeout=20)
            if r.status_code == 200:
                j = r.json()
                LV_SHA["sha"] = j.get("sha")
                data = json.loads(base64.b64decode(j["content"]).decode("utf-8"))
            elif r.status_code != 404:
                print("levels load error", r.status_code, flush=True)
        elif os.path.exists(LV_PATH):
            data = json.loads(open(LV_PATH, encoding="utf-8").read())
    except Exception:
        traceback.print_exc()
    with LV_LOCK:
        LV_STORE["levels"] = dict(data.get("levels", {}))
    LV_READY.set()


def lv_save():
    with LV_LOCK:
        payload = json.dumps(LV_STORE, ensure_ascii=False, indent=1)
        token, repo = lv_cfg()
        try:
            if not (token and repo):
                open(LV_PATH, "w", encoding="utf-8").write(payload)
                return
            url = "https://api.github.com/repos/" + repo + "/contents/" + LV_PATH
            for attempt in range(3):
                body = {"message": "levels log", "content": base64.b64encode(payload.encode("utf-8")).decode("ascii")}
                if LV_SHA["sha"]:
                    body["sha"] = LV_SHA["sha"]
                r = requests.put(url, headers=lv_headers(token), json=body, timeout=25)
                if r.status_code in (200, 201):
                    LV_SHA["sha"] = r.json()["content"]["sha"]
                    return
                if r.status_code in (409, 422):
                    g2 = requests.get(url, headers=lv_headers(token), timeout=20)
                    LV_SHA["sha"] = g2.json().get("sha") if g2.status_code == 200 else None
                    continue
                print("levels save error", r.status_code, r.text[:150], flush=True)
                return
        except Exception:
            traceback.print_exc()


# ===================== خواندن و نمایش خوشه‌ها =====================
def lv_get(sym):
    """(لیست خوشه‌ها، سن به ساعت، قدیمی؟)"""
    rec = LV_STORE["levels"].get(sym.upper())
    if not rec or not rec.get("levels"):
        return [], None, False
    age = (time.time() - rec.get("ts", 0)) / 3600.0
    if age > LV_MAX_H:
        return [], age, True
    return list(rec["levels"]), age, False


def lv_num(tok):
    t = tok.strip().lower().translate(LV_DIGITS).replace(",", "").replace("،", "")
    mult = 1.0
    if t.endswith("k"):
        mult, t = 1e3, t[:-1]
    elif t.endswith("m"):
        mult, t = 1e6, t[:-1]
    try:
        v = float(t) * mult
        return v if v > 0 else None
    except Exception:
        return None


def lv_split(levels, price):
    below = sorted([x for x in levels if x < price], reverse=True)
    above = sorted([x for x in levels if x > price])
    return below, above


def lv_age_txt(age):
    return "کمتر از ۱ ساعت" if age is None or age < 1 else format(age, ".0f") + " ساعت"


def lv_section_lines(sym, price, levels, age):
    below, above = lv_split(levels, price)
    L = ["🧲 خوشه‌های لیکوئید شدن " + sym + " (ثبت دستی، " + lv_age_txt(age) + " پیش):"]
    if above:
        L.append("  ⬆️ بالای قیمت: " + "، ".join(price_s(u) + " (" + format((u / price - 1) * 100, "+.1f") + "٪)" for u in above[:4]))
    if below:
        L.append("  ⬇️ پایین قیمت: " + "، ".join(price_s(c) + " (" + format((c / price - 1) * 100, "+.1f") + "٪)" for c in below[:4]))
    return L


def lv_lines_for(sym, price):
    """خطوط آماده برای اضافه شدن به هر پیام؛ [] اگر خوشه‌ای نیست."""
    levels, age, expired = lv_get(sym)
    if expired:
        return ["🧲 خوشه‌های ثبت‌شده برای " + sym + " قدیمی‌اند (" + lv_age_txt(age) + " پیش). با /levels دوباره ثبت کنید."]
    if not levels or not price:
        return []
    return lv_section_lines(sym, price, levels, age)

# ===================== اصلاح پلن با خوشه‌ها =====================
def lv_adjust(sig, atr1, levels):
    """ورود، حد ضرر و اهداف را با خوشه‌ها اصلاح می‌کند و لیست توضیح‌ها را برمی‌گرداند."""
    sg = 1.0 if sig["dir"] == "long" else -1.0
    price, entry, stop = sg * sig["price"], sg * sig["entry"], sg * sig["stop"]
    cl = sorted([sg * x for x in levels])
    below = sorted([c for c in cl if c < price], reverse=True)    # در فضای «خرید»: خوشه‌های زیر قیمت
    above = sorted([c for c in cl if c > price])
    show = lambda v: price_s(sg * v)
    sweep_word = "پایین" if sg > 0 else "بالا"
    notes = []
    near = [c for c in below if price - c <= 4 * atr1]
    if near:
        e2 = near[0] + 0.2 * atr1
        if e2 < entry:
            entry = e2
            notes.append("ورود را کمی آن‌طرف خوشه‌ی " + sweep_word + " (" + show(near[0]) +
                         ") گذاشتم؛ قیمت اغلب اول به خوشه می‌رسد و بعد برمی‌گردد.")
    deep = [c for c in below if c < entry and entry - c <= 3.0 * atr1]
    if deep:
        stop_c = min(deep) - 0.5 * atr1
        if entry - stop_c <= 3.5 * atr1 and stop_c < stop:
            stop = stop_c
            notes.append("حد ضرر را پشت عمیق‌ترین خوشه‌ی نزدیک (" + show(min(deep)) + ") بردم تا شکار نشود.")
    for c in below:
        if c <= entry and abs(stop - c) < 0.3 * atr1:
            stop = c - 0.5 * atr1
            notes.append("حد ضرر روی یک خوشه بود؛ پشتش جابه‌جا شد.")
            break
    R = entry - stop
    if R <= 0:
        R = 0.8 * atr1
        stop = entry - R
    t1, t2 = entry + 1.5 * R, entry + 2.5 * R
    caps = sorted([u - 0.2 * atr1 for u in above if u - 0.2 * atr1 > entry])
    if caps:
        if caps[0] < t1:
            t1 = caps[0]
            notes.append("هدف ۱ را کمی قبل از خوشه‌ی مقابل (" + show(caps[0] + 0.2 * atr1) + ") گذاشتم؛ قیمت اغلب همان‌جا برمی‌گردد.")
        if len(caps) > 1 and caps[1] < t2:
            t2 = max(caps[1], t1 + 0.3 * R)
        elif caps[0] < t2:
            t2 = min(t2, t1 + 0.5 * R)
            notes.append("هدف ۲ فقط در صورت عبور تأییدشده از آن خوشه معتبر است.")
    rr1 = (t1 - entry) / R if R > 0 else 0
    if rr1 < 1.2:
        notes.append("بعد از اعمال خوشه‌ها نسبت سود به ریسک فقط " + format(rr1, ".1f") + " است؛ ورود توصیه نمی‌شود.")
        sig["grade"] = "C"
    sig["entry"], sig["stop"], sig["t1"], sig["t2"] = sg * entry, sg * stop, sg * t1, sg * t2
    sig["risk_pct"] = R / abs(sg * entry) * 100 if entry else 0
    sig["size_pct"] = min(100.0, 100.0 / sig["risk_pct"]) if sig["risk_pct"] > 0 else 0
    sig["rr1"] = rr1
    return notes


def lv_plan_lines(sig):
    """پلن فشرده برای /report."""
    L = []
    if not sig["dir"]:
        L.append("⏸ بدون معامله (صبر): تایم‌فریم‌ها هم‌جهت نیستند.")
    else:
        long = sig["dir"] == "long"
        L.append(("📈 پوزیشن: خرید (Long)" if long else "📉 پوزیشن: فروش (Short)") + " | درجه‌ی اعتماد: " + sig["grade"])
        L.append("📍 ورود: " + price_s(sig["entry"]) + " | 🛑 حد ضرر: " + price_s(sig["stop"]) +
                 " (ریسک ≈ " + format(sig["risk_pct"], ".1f") + "٪)")
        L.append("🎯 هدف ۱: " + price_s(sig["t1"]) + " | هدف ۲: " + price_s(sig["t2"]))
        L.append("💰 اندازه‌ی معامله با ریسک ۱٪ سرمایه ≈ " + format(sig["size_pct"], ".0f") + "٪ سرمایه")
    return L


# ===================== دریافت قیمت و دستور /levels =====================
def lv_price(sym):
    order = MAJOR_ORDER if sym in ("BTC", "ETH") else ALT_ORDER
    coin_nosrc.pop(sym, None)
    rows, _ = get_klines(sym, "1h", 3, order)
    return float(rows[-1][4]) if rows else None


LV_USAGE = ("🧲 ثبت خوشه‌های لیکوئید شدن (از نقشه‌ی CoinGlass یا هر نقشه‌ی دیگر)\n"
            "مثال: /levels BTC 98k 95.5k 91000 88k\n"
            "عددهای بالاتر از قیمت = خوشه‌ی بالا، پایین‌تر = خوشه‌ی پایین (خودکار تشخیص داده می‌شود).\n"
            "/levels ← دیدن ثبت‌شده‌ها\n"
            "/levels BTC clear ← پاک کردن BTC | /levels clear ← پاک کردن همه\n"
            "اعتبار هر ثبت " + format(LV_MAX_H, ".0f") + " ساعت است؛ نقشه عوض شد دوباره ثبت کنید.")


def lv_show_all():
    if not LV_STORE["levels"]:
        send("هنوز خوشه‌ای ثبت نشده است.\n\n" + LV_USAGE)
        return
    L = ["🧲 خوشه‌های ثبت‌شده:"]
    for sym, rec in LV_STORE["levels"].items():
        age = (time.time() - rec.get("ts", 0)) / 3600.0
        st = " (قدیمی، دیگر استفاده نمی‌شود)" if age > LV_MAX_H else ""
        L.append("• " + sym + ": " + "، ".join(price_s(x) for x in sorted(rec["levels"], reverse=True)) +
                 " | " + lv_age_txt(age) + " پیش" + st)
    send("\n".join(L) + "\n\n" + LV_USAGE)


def lv_command(raw):
    LV_READY.wait(20)
    toks = [] if raw == LV_BTN else raw.split()[1:]
    if not toks:
        lv_show_all()
        return
    if len(toks) == 1 and toks[0].lower() == "clear":
        LV_STORE["levels"].clear()
        threading.Thread(target=lv_save, daemon=True).start()
        send("🧹 همه‌ی خوشه‌ها پاک شد.")
        return
    sym = "BTC"
    if re.fullmatch(r"[A-Za-z]{2,10}", toks[0]) and lv_num(toks[0]) is None:
        sym = toks[0].upper()
        toks = toks[1:]
    if toks and toks[0].lower() == "clear":
        LV_STORE["levels"].pop(sym, None)
        threading.Thread(target=lv_save, daemon=True).start()
        send("🧹 خوشه‌های " + sym + " پاک شد.")
        return
    nums = [lv_num(t) for t in toks]
    vals = [v for v in nums if v is not None]
    bad_tokens = [t for t, v in zip(toks, nums) if v is None]
    if not vals:
        send("عددی پیدا نشد.\n\n" + LV_USAGE)
        return
    price = lv_price(sym)
    rejected = []
    if price:
        ok = [v for v in vals if 0.4 * price <= v <= 2.5 * price]
        rejected = [v for v in vals if v not in ok]
        vals = ok
    if not vals:
        send("عددها با قیمت فعلی " + sym + " (" + price_s(price) + ") جور نیست. دوباره و با دقت وارد کنید.")
        return
    vals = sorted(set(vals))[:12]
    LV_STORE["levels"][sym] = {"ts": time.time(), "levels": vals}
    threading.Thread(target=lv_save, daemon=True).start()
    msg = ["✅ خوشه‌های " + sym + " ثبت شد (اعتبار " + format(LV_MAX_H, ".0f") + " ساعت)."]
    if price:
        msg += lv_section_lines(sym, price, vals, 0)
    else:
        msg.append("خوشه‌ها: " + "، ".join(price_s(v) for v in vals) + " (قیمت فعلی برای بررسی دریافت نشد)")
    if rejected:
        msg.append("⚠️ این عددها با قیمت جور نبود و حذف شد: " + "، ".join(price_s(v) for v in rejected))
    if bad_tokens:
        msg.append("⚠️ این موارد عدد نبود: " + "، ".join(bad_tokens))
    msg.append("از این به بعد در /signal، /report، هشدارها و /analysis برای " + sym + " استفاده می‌شود.")
    send("\n".join(msg))


def lv_handle_update(u):
    m = u.get("message") or {}
    raw = (m.get("text") or "").strip()
    low = raw.lower().split("@")[0]
    if not (raw == LV_BTN or low == "/levels" or low.startswith("/levels ")):
        return
    cid = str(m.get("chat", {}).get("id", ""))
    allowed = CHAT_ID or str((state or {}).get("chat_id") or "")
    if allowed and cid != str(allowed):
        return
    if time.time() - m.get("date", 0) > 180:
        return
    LV_POOL.submit(guarded, lv_command, raw)


# ===================== اتصال به بقیه‌ی بخش‌ها =====================
def lv_report_plan(base):
    tr = LV_MODS.get("trade")
    if tr is None:
        return ""
    sig = tr.tr_signal(base)
    if not sig.get("ok"):
        return ""
    L = ["━━━━━━━━━━", "📍 پلن معامله‌ی " + base + " (هماهنگ با /signal)"] + lv_plan_lines(sig)
    extra = sig.get("lv_lines")
    if extra:
        L.append("")
        L += extra
    else:
        L.append("💡 برای دقیق‌تر شدن ورود و خروج، خوشه‌های لیکوئید شدن را با /levels ثبت کنید.")
    return "\n".join(L)


def install(g):
    threading.Thread(target=lv_load, daemon=True).start()
    try:
        import signals, trade, more
        LV_MODS.update({"signals": signals, "trade": trade, "more": more})
    except Exception:
        traceback.print_exc()
    signals = LV_MODS.get("signals")
    trade = LV_MODS.get("trade")
    more = LV_MODS.get("more")

    if signals is not None:
        orig_block = signals.sg_block

        def lv_sg_block(info, ev):
            txt = orig_block(info, ev)
            try:
                extra = lv_lines_for(info["sym"], info["price"])
                if extra:
                    txt = txt + "\n".join(extra) + "\n"
            except Exception:
                traceback.print_exc()
            return txt

        signals.sg_block = lv_sg_block

    if trade is not None:
        orig_sig = trade.tr_signal
        orig_txt = trade.tr_text

        def lv_tr_signal(sym):
            sig = orig_sig(sym)
            try:
                if not sig.get("ok"):
                    return sig
                levels, age, expired = lv_get(sym)
                if expired:
                    sig["lv_lines"] = lv_lines_for(sym, sig["price"])
                    return sig
                if not levels:
                    return sig
                lines = lv_section_lines(sym, sig["price"], levels, age)
                if sig.get("dir"):
                    df, _ = trade.tr_fetch(sym, "1h", 100)
                    atr1 = float(atr(df).iloc[-1]) if df is not None else 0.0
                    if atr1 and not np.isnan(atr1):
                        notes = lv_adjust(sig, atr1, levels)
                        if notes:
                            lines.append("🔧 پلن با خوشه‌ها اصلاح شد:")
                            lines += ["  • " + n for n in notes]
                sig["lv_lines"] = lines
            except Exception:
                traceback.print_exc()
            return sig

        def lv_tr_text(sig):
            t = orig_txt(sig)
            lines = sig.get("lv_lines")
            if not lines:
                return t
            block = "\n".join(lines)
            marker = "\nاین یک تحلیل آماری است"
            if marker in t:
                return t.replace(marker, "\n" + block + "\n" + marker, 1)
            return t + "\n\n" + block

        trade.tr_signal = lv_tr_signal
        trade.tr_text = lv_tr_text

    if more is not None:
        orig_cb = more.md_coin_block

        def lv_cb(i, r):
            txt = orig_cb(i, r)
            try:
                if r.get("ok"):
                    extra = lv_lines_for(r["sym"], r["price"])
                    if extra:
                        txt = txt + "\n" + "\n".join(extra)
            except Exception:
                traceback.print_exc()
            return txt

        more.md_coin_block = lv_cb

    orig_an = g["analyze"]

    def analyze_lv(base, news, fg):
        txt, path, total = orig_an(base, news, fg)
        if txt:
            try:
                plan = lv_report_plan(base)
                if plan:
                    txt = txt + "\n\n" + plan
            except Exception:
                traceback.print_exc()
        return txt, path, total

    g["analyze"] = analyze_lv

    try:
        import extra
        extra.PP_KEYS.insert(3, [LV_BTN])
        extra.PP_BTN[LV_BTN] = "/levels"
        extra.PP_COMMANDS[:0] = [("levels", "ثبت خوشه‌های لیکوئید شدن (CoinGlass)")]
    except Exception:
        traceback.print_exc()

    tg0 = g["tg"]

    def tg_lv(method, **kw):
        r = tg0(method, **kw)
        if method == "getUpdates":
            try:
                if r and r.get("ok"):
                    for u in r.get("result", []):
                        lv_handle_update(u)
            except Exception:
                traceback.print_exc()
        return r

    g["tg"] = tg_lv
    globals().update({k: v for k, v in g.items() if not k.startswith("__") and not k.startswith("lv_")})
    g["log"]("افزونه‌ی خوشه‌های لیکوئید شدن فعال شد (اعتبار " + format(LV_MAX_H, ".0f") + " ساعت)")
