# -*- coding: utf-8 -*-
"""
arz.py : اخبار ارزدیجیتال (arzdigital.com) داخل ربات
هر ۵ دقیقه خبرهای تازه را می‌خواند. خبر مهم (با کلمه‌های کلیدی) جداگانه با 🔴 می‌آید و بقیه در یک پیام جمع‌شده.
روش خواندن: اول RSS سایت، اگر نشد صفحه‌ی اخبار سایت، و اگر نام کانال تلگرام را در ARZ_TG_CHANNEL بگذارید آن هم.
دستور /arz : وضعیت خواندن (کدام آدرس جواب داد یا مسدود بود) + آخرین خبرها.
"""
import html as htmllib
import re, threading, time, traceback
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from concurrent.futures import ThreadPoolExecutor

import requests

ARZ_FEEDS = ["https://arzdigital.com/feed/",
             "https://arzdigital.com/blog/feed/",
             "https://arzdigital.com/blog/category/news/feed/",
             "https://arzdigital.com/breaking/feed/"]
ARZ_PAGES = ["https://arzdigital.com/blog/category/news/", "https://arzdigital.com/"]
ARZ_TG_CHANNEL = ""            # اگر نام کانال تلگرام ارزدیجیتال را می‌دانید (بدون @) اینجا بنویسید، مثلاً "نام_کانال"
ARZ_INTERVAL_MIN = 5
ARZ_MAX_DIGEST = 10
ARZ_MAX_IMPORTANT = 5
ARZ_ONLY_IMPORTANT = False     # True = فقط خبرهای مهم بیاید
ARZ_MAX_AGE_H = 6
ARZ_BTN = "📰 ارزدیجیتال"
ARZ_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                             "Chrome/124.0 Safari/537.36",
               "Accept-Language": "fa,en;q=0.8", "Accept": "text/html,application/xml,application/rss+xml;q=0.9,*/*;q=0.5"}
ARZ_IMPORTANT = ["فدرال رزرو", "نرخ بهره", "تورم", "ETF", "اتی‌اف", "هک", "سرقت", "تحریم", "ممنوع", "دستگیر", "ورشکست",
                 "SEC", "کمیسیون بورس", "سقوط", "ریزش", "رکورد", "سقف تاریخی", "لیکوئید", "فوری", "بلک‌راک", "ترامپ"]
ARZ_NORM = str.maketrans({"ي": "ی", "ك": "ک", "ۀ": "ه", "ة": "ه", "أ": "ا", "إ": "ا", "ؤ": "و"})
ARZ_SEEN = set()
ARZ_STATE = {"report": [], "src": None, "ts": 0.0, "items": [], "fails": 0, "warned": False}
ARZ_POOL = ThreadPoolExecutor(max_workers=2)


def arz_norm(s):
    return (s or "").translate(ARZ_NORM).replace("\u200c", "").replace(" ", "").lower()


ARZ_KW = [arz_norm(k) for k in ARZ_IMPORTANT]


def arz_is_important(title):
    t = arz_norm(title)
    return any(k in t for k in ARZ_KW)


# ===================== دریافت =====================
def arz_get(url):
    try:
        r = requests.get(url, headers=ARZ_HEADERS, timeout=20)
        return r.status_code, r.text
    except Exception as e:
        return 0, str(e)[:80]


def arz_blocked(status, text):
    low = (text or "")[:3000].lower()
    return status in (403, 429, 503) or "just a moment" in low or "cf-chl" in low or "attention required" in low


def arz_clean(s, n=160):
    s = re.sub(r"<[^>]+>", " ", htmllib.unescape(s or ""))
    return re.sub(r"\s+", " ", s).strip()[:n]


def arz_parse_rss(text):
    root = ET.fromstring(text.encode("utf-8"))
    items = []
    for it in root.iter("item"):
        title = arz_clean(it.findtext("title"), 300)
        link = (it.findtext("link") or "").strip()
        ts = None
        pd_ = it.findtext("pubDate")
        if pd_:
            try:
                ts = parsedate_to_datetime(pd_).timestamp()
            except Exception:
                ts = None
        if title and link:
            items.append({"title": title, "link": link, "sum": arz_clean(it.findtext("description")), "ts": ts})
    return items


def arz_parse_html(text):
    items, seen = [], set()
    for m in re.finditer(r'<a\s[^>]*href="(https://arzdigital\.com/[^"#?]+)"[^>]*>(.*?)</a>', text, re.S | re.I):
        url, inner = m.group(1), m.group(2)
        path = url.replace("https://arzdigital.com", "")
        if any(x in path for x in ("/category/", "/authors/", "/tag/", "/price", "/coins", "/exchange", "/portfolio",
                                   "/wp-", "/page/", "/feed")):
            continue
        if path.strip("/") == "":
            continue
        title = arz_clean(inner, 300)
        if len(title) < 25 or not re.search(r"[\u0600-\u06FF]", title) or url in seen:
            continue
        seen.add(url)
        items.append({"title": title, "link": url, "sum": "", "ts": None})
    return items[:40]


def arz_parse_tg(text, ch):
    items = []
    for blk in text.split("tgme_widget_message_wrap")[1:]:
        pm = re.search(r'data-post="' + re.escape(ch) + r'/(\d+)"', blk)
        tm = re.search(r'tgme_widget_message_text[^>]*>(.*?)</div>', blk, re.S)
        if not (pm and tm):
            continue
        body = arz_clean(tm.group(1), 400)
        if len(body) < 15:
            continue
        ts = None
        dm = re.search(r'<time[^>]*datetime="([^"]+)"', blk)
        if dm:
            try:
                ts = datetime.fromisoformat(dm.group(1).replace("Z", "+00:00")).timestamp()
            except Exception:
                ts = None
        title = re.split(r"[\n.؟!]", body, 1)[0][:140] or body[:140]
        items.append({"title": title, "link": "https://t.me/" + ch + "/" + pm.group(1), "sum": body[:160], "ts": ts})
    return items


def arz_collect():
    rep = []
    for url in ARZ_FEEDS:
        st, text = arz_get(url)
        if st == 200:
            try:
                its = arz_parse_rss(text)
            except Exception:
                its = []
            if its:
                rep.append("✅ RSS " + url + " ← " + str(len(its)) + " خبر")
                return its, "RSS", rep
            rep.append("⚠️ " + url + " ← پاسخ ۲۰۰ ولی فید معتبر نبود")
        elif arz_blocked(st, text):
            rep.append("⛔ " + url + " ← مسدود یا چالش امنیتی (" + str(st) + ")")
        else:
            rep.append("❌ " + url + " ← " + (str(st) if st else "اتصال برقرار نشد: " + text))
    for url in ARZ_PAGES:
        st, text = arz_get(url)
        if st == 200:
            its = arz_parse_html(text)
            if its:
                rep.append("✅ صفحه‌ی سایت " + url + " ← " + str(len(its)) + " خبر (روش جایگزین)")
                return its, "HTML", rep
            rep.append("⚠️ " + url + " ← باز شد ولی خبری در آن تشخیص داده نشد")
        elif arz_blocked(st, text):
            rep.append("⛔ " + url + " ← مسدود یا چالش امنیتی (" + str(st) + ")")
        else:
            rep.append("❌ " + url + " ← " + (str(st) if st else "اتصال برقرار نشد: " + text))
    if ARZ_TG_CHANNEL:
        st, text = arz_get("https://t.me/s/" + ARZ_TG_CHANNEL)
        if st == 200:
            its = arz_parse_tg(text, ARZ_TG_CHANNEL)
            if its:
                rep.append("✅ کانال تلگرام " + ARZ_TG_CHANNEL + " ← " + str(len(its)) + " پیام")
                return its, "TG", rep
        rep.append("❌ کانال تلگرام " + ARZ_TG_CHANNEL + " ← " + (str(st) if st else "اتصال برقرار نشد"))
    return [], None, rep


# ===================== ارسال =====================
def arz_fmt_time(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M") if ts else ""


def arz_send_items(new):
    imp = [x for x in new if arz_is_important(x["title"])]
    rest = [x for x in new if not arz_is_important(x["title"])]
    key = lambda x: x["ts"] or 0
    for it in sorted(imp, key=key)[:ARZ_MAX_IMPORTANT]:
        L = ["🔴 خبر مهم — ارزدیجیتال", it["title"]]
        if it["sum"] and it["sum"] != it["title"]:
            L.append(it["sum"])
        L.append(("⏱ " + arz_fmt_time(it["ts"]) + " | " if it["ts"] else "") + "🔗 " + it["link"])
        send("\n".join(L))
    if len(imp) > ARZ_MAX_IMPORTANT:
        rest = imp[ARZ_MAX_IMPORTANT:] + rest
    if rest and not ARZ_ONLY_IMPORTANT:
        rest = sorted(rest, key=key)
        L = ["📰 اخبار تازه‌ی ارزدیجیتال (" + str(len(rest)) + " خبر)"]
        for it in rest[-ARZ_MAX_DIGEST:]:
            L.append("• " + it["title"] + "\n  🔗 " + it["link"])
        if len(rest) > ARZ_MAX_DIGEST:
            L.append("و " + str(len(rest) - ARZ_MAX_DIGEST) + " خبر دیگر (قدیمی‌تر)")
        send("\n".join(L))


def arz_cycle(first):
    items, src, rep = arz_collect()
    ARZ_STATE.update({"report": rep, "src": src, "ts": time.time(), "items": items})
    if not items:
        ARZ_STATE["fails"] += 1
        if ARZ_STATE["fails"] >= 3 and not ARZ_STATE["warned"]:
            ARZ_STATE["warned"] = True
            send("⚠️ خبرهای ارزدیجیتال خوانده نمی‌شود (سایت ممکن است سرورهای خارج از ایران را مسدود کرده باشد). "
                 "برای دیدن دلیلش /arz را بفرستید.")
        return
    ARZ_STATE["fails"] = 0
    now = time.time()
    new = []
    for it in items:
        k = it["link"]
        if k in ARZ_SEEN:
            continue
        ARZ_SEEN.add(k)
        if first:
            continue            # دور اول فقط حافظه را پر می‌کند تا خبرهای قدیمی دوباره نیاید
        if it["ts"] and now - it["ts"] > ARZ_MAX_AGE_H * 3600:
            continue
        new.append(it)
    if len(ARZ_SEEN) > 5000:
        ARZ_SEEN.clear()
    if new:
        arz_send_items(new)


def arz_loop():
    time.sleep(60)
    first = True
    while True:
        try:
            arz_cycle(first)
            first = False
        except Exception:
            traceback.print_exc()
        time.sleep(ARZ_INTERVAL_MIN * 60)


# ===================== دستور /arz =====================
def arz_status():
    send("⏳ در حال بررسی اخبار ارزدیجیتال …")
    items, src, rep = arz_collect()
    L = ["📰 وضعیت اخبار ارزدیجیتال"] + rep
    if items:
        L.append("\nآخرین خبرها:")
        for it in items[:8]:
            L.append("• " + ("🔴 " if arz_is_important(it["title"]) else "") + it["title"] + "\n  🔗 " + it["link"])
    else:
        L.append("\n❌ هیچ خبری گرفته نشد. اگر همه‌ی آدرس‌ها «مسدود» یا «اتصال برقرار نشد» بودند، احتمالاً سایت سرورهای "
                 "خارج از ایران (GitHub) را نمی‌پذیرد. اگر نام کانال تلگرام ارزدیجیتال را بدهید، از آن می‌خوانم.")
    send("\n".join(L))


def arz_handle_update(u):
    m = u.get("message") or {}
    raw = (m.get("text") or "").strip()
    low = raw.lower().split("@")[0]
    if not (low == "/arz" or raw == ARZ_BTN):
        return
    cid = str(m.get("chat", {}).get("id", ""))
    allowed = CHAT_ID or str((state or {}).get("chat_id") or "")
    if allowed and cid != str(allowed):
        return
    if time.time() - m.get("date", 0) > 180:
        return
    ARZ_POOL.submit(guarded, arz_status)


def install(g):
    try:
        import extra
        extra.PP_KEYS.insert(4, [ARZ_BTN])
        extra.PP_BTN[ARZ_BTN] = "/arz"
        extra.PP_COMMANDS[:0] = [("arz", "اخبار ارزدیجیتال (وضعیت و آخرین خبرها)")]
    except Exception:
        traceback.print_exc()
    tg0 = g["tg"]

    def tg_arz(method, **kw):
        r = tg0(method, **kw)
        if method == "getUpdates":
            try:
                if r and r.get("ok"):
                    for u in r.get("result", []):
                        arz_handle_update(u)
            except Exception:
                traceback.print_exc()
        return r

    g["tg"] = tg_arz
    globals().update({k: v for k, v in g.items() if not k.startswith("__") and not k.startswith("arz_")})
    threading.Thread(target=arz_loop, daemon=True).start()
    g["log"]("افزونه‌ی اخبار ارزدیجیتال فعال شد (هر " + str(ARZ_INTERVAL_MIN) + " دقیقه)")
