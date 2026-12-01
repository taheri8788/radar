# -*- coding: utf-8 -*-
"""
ai.py : افزونه‌ی پرسش و پاسخ
هر پیامی که آخرش «?» یا «؟» باشد را از هوش مصنوعی می‌پرسد و کوتاه جواب می‌دهد.
ترتیب استفاده (هر کدام کلید داشته باشید): Claude ← Gemini ← هر سرویس سازگار با OpenAI ← Pollinations (بدون کلید)
"""
import os, re, time, threading, traceback
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

import requests

AI_POOL = ThreadPoolExecutor(max_workers=3)
AI_HISTORY = {}          # chat_id -> لیست (سؤال، جواب) برای سؤال‌های پشت‌سرهم
AI_MAX_HISTORY = 4
AI_MAX_Q = 1500
AI_STATS = {"ok": 0, "fail": 0, "last_provider": None}


def ai_system_prompt(g):
    try:
        now = datetime.now(g["TZ"]).strftime("%Y-%m-%d %H:%M")
    except Exception:
        now = ""
    return ("تو دستیار کوتاه‌جواب یک ربات تلگرام هستی. همیشه به فارسی ساده و کوتاه جواب بده. "
            "اگر سؤال از نوع بله/خیر است، جواب را با «بله» یا «خیر» شروع کن و حداکثر یک یا دو جمله دلیل بیاور. "
            "برای بقیه‌ی سؤال‌ها حداکثر چهار جمله جواب بده. اگر مطمئن نیستی صادقانه بگو «مطمئن نیستم». "
            "تو به اینترنت و قیمت لحظه‌ای دسترسی نداری؛ اگر سؤال درباره‌ی قیمت یا خبر امروز بود بگو که برای آن "
            "از دستورهای /analysis یا /news ربات استفاده کند. درباره‌ی خرید و فروش ارز دیجیتال توصیه‌ی قطعی نده "
            "و یک جمله‌ی کوتاه درباره‌ی ریسک بگذار. تاریخ و ساعت الان (به وقت تهران): " + now)


def ai_messages(history, question):
    msgs = []
    for q, a in history[-AI_MAX_HISTORY:]:
        msgs.append({"role": "user", "content": q})
        msgs.append({"role": "assistant", "content": a})
    msgs.append({"role": "user", "content": question})
    return msgs


# ---------- سرویس‌ها ----------
def ai_claude(system, msgs):
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        return None
    model = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5").strip()
    r = requests.post("https://api.anthropic.com/v1/messages", timeout=40,
                      headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                      json={"model": model, "max_tokens": 500, "system": system, "messages": msgs})
    j = r.json()
    if r.status_code != 200:
        raise RuntimeError("claude " + str(r.status_code) + " " + str(j)[:200])
    return "".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text")


def ai_gemini(system, msgs):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return None
    model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
    contents = [{"role": "user" if m["role"] == "user" else "model", "parts": [{"text": m["content"]}]} for m in msgs]
    r = requests.post("https://generativelanguage.googleapis.com/v1beta/models/" + model + ":generateContent",
                      timeout=40, headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                      json={"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
                            "generationConfig": {"maxOutputTokens": 700, "temperature": 0.4}})
    j = r.json()
    if r.status_code != 200:
        raise RuntimeError("gemini " + str(r.status_code) + " " + str(j)[:200])
    parts = j["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts)


def ai_openai_compat(system, msgs):
    base = os.environ.get("AI_BASE_URL", "").strip()
    key = os.environ.get("AI_API_KEY", "").strip()
    model = os.environ.get("AI_MODEL", "").strip()
    if not (base and key and model):
        return None
    r = requests.post(base.rstrip("/") + "/chat/completions", timeout=40,
                      headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                      json={"model": model, "max_tokens": 500, "temperature": 0.4,
                            "messages": [{"role": "system", "content": system}] + msgs})
    j = r.json()
    if r.status_code != 200:
        raise RuntimeError("openai-compat " + str(r.status_code) + " " + str(j)[:200])
    return j["choices"][0]["message"]["content"]


def ai_pollinations(system, msgs):
    model = os.environ.get("POLLINATIONS_MODEL", "openai-fast").strip()
    r = requests.post("https://text.pollinations.ai/openai", timeout=45,
                      headers={"Content-Type": "application/json"},
                      json={"model": model, "max_tokens": 500,
                            "messages": [{"role": "system", "content": system}] + msgs})
    if r.status_code != 200:
        raise RuntimeError("pollinations " + str(r.status_code))
    return r.json()["choices"][0]["message"]["content"]


AI_PROVIDERS = [("Claude", ai_claude), ("Gemini", ai_gemini), ("AI", ai_openai_compat),
                ("Pollinations (رایگان)", ai_pollinations)]


def ai_clean(text):
    text = (text or "").strip()
    text = re.sub(r"\n*-{3,}\n*.*pollinations.*$", "", text, flags=re.I | re.S)
    lines = [ln for ln in text.splitlines() if "pollinations" not in ln.lower()]
    text = "\n".join(lines).strip()
    return text[:3500]


def ai_ask(g, cid, question):
    system = ai_system_prompt(g)
    hist = AI_HISTORY.get(cid, [])
    msgs = ai_messages(hist, question)
    errors = []
    for label, fn in AI_PROVIDERS:
        try:
            out = fn(system, msgs)
            out = ai_clean(out)
            if out:
                AI_STATS["ok"] += 1
                AI_STATS["last_provider"] = label
                hist.append((question, out))
                AI_HISTORY[cid] = hist[-AI_MAX_HISTORY:]
                return out, label
        except Exception as e:
            errors.append(label + ": " + str(e)[:120])
    AI_STATS["fail"] += 1
    print("AI errors:", errors, flush=True)
    return None, errors


def ai_answer(g, tg0, cid, message_id, question):
    try:
        tg0("sendChatAction", data={"chat_id": cid, "action": "typing"})
        out, label = ai_ask(g, cid, question[:AI_MAX_Q])
        if out:
            text = out + "\n\n🤖 " + label
        else:
            text = "⚠️ هوش مصنوعی الان در دسترس نیست (محدودیت یا خطا). چند دقیقه بعد دوباره بپرسید."
        data = {"chat_id": cid, "text": text}
        if message_id:
            data["reply_to_message_id"] = message_id
            data["allow_sending_without_reply"] = "true"
        tg0("sendMessage", data=data)
    except Exception:
        traceback.print_exc()


def ai_handle_update(g, tg0, u):
    m = u.get("message") or {}
    text = (m.get("text") or "").strip()
    if not text or text.startswith("/"):
        return
    if not (text.endswith("?") or text.endswith("؟")):
        return
    cid = str(m.get("chat", {}).get("id", ""))
    allowed = g.get("CHAT_ID") or str((g.get("state") or {}).get("chat_id") or "")
    if allowed and cid != str(allowed):
        return
    if time.time() - m.get("date", 0) > 180:
        return          # پیام قدیمی (مثلاً بعد از ری‌استارت) را جواب نده
    AI_POOL.submit(ai_answer, g, tg0, cid, m.get("message_id"), text)


def install(g):
    tg0 = g["tg"]

    def tg_ai(method, **kw):
        r = tg0(method, **kw)
        if method == "getUpdates":
            try:
                if r and r.get("ok"):
                    for u in r.get("result", []):
                        ai_handle_update(g, tg0, u)
            except Exception:
                traceback.print_exc()
        return r

    g["tg"] = tg_ai
    names = [n for n, f in AI_PROVIDERS]
    g["log"]("افزونه‌ی پرسش و پاسخ فعال شد؛ سرویس‌ها: " + "، ".join(names))
