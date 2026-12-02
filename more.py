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
