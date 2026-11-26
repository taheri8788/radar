import json
import os
import time

import requests

API = "https://api.dexscreener.com"
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
STATE_FILE = "state.json"

CFG = {
    "MIN_LIQ": 15_000,
    "MAX_LIQ": 3_000_000,
    "MAX_MCAP": 100_000_000,
    "MIN_AGE_H": 3,
    "MAX_AGE_D": 90,
    "MAX_CH1H": 8,
    "MAX_CH6H": 25,
    "MAX_CH24H": 60,
    "MIN_TX_H1": 40,
    "MIN_SCORE": 70,
    "COOLDOWN_H": 12,
}

SEARCH_TERMS = ["pump", "meme", "ai", "pepe", "dog", "cat", "trump", "sol", "base", "bnb", "inu", "moon"]


def get(url, retries=3):
    for i in range(retries):
        try:
            r = requests.get(url, timeout=15, headers={"Accept": "application/json"})
            if r.status_code == 200:
                return r.json()
            if r.status_code == 429:
                time.sleep(3 * (i + 1))
        except Exception:
            time.sleep(2)
    return None


def send(text):
    if not TOKEN or not CHAT:
        print("Telegram not configured:\n", text)
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={"chat_id": CHAT, "text": text, "disable_web_page_preview": "true"},
            timeout=15,
        )
    except Exception as e:
        print("send failed", e)


def collect_pairs():
    by_chain = {}
    pairs = {}

    def add_tokens(items):
        for it in items or []:
            if isinstance(it, dict) and it.get("chainId") and it.get("tokenAddress"):
                by_chain.setdefault(it["chainId"], set()).add(it["tokenAddress"])

    add_tokens(get(f"{API}/token-profiles/latest/v1"))
    add_tokens(get(f"{API}/token-boosts/latest/v1"))
    add_tokens(get(f"{API}/token-boosts/top/v1"))

    for q in SEARCH_TERMS:
        data = get(f"{API}/latest/dex/search?q={q}")
        for p in (data or {}).get("pairs", []) or []:
            pairs[p.get("pairAddress")] = p
        time.sleep(0.25)

    for chain, addrs in by_chain.items():
        addrs = list(addrs)
        for i in range(0, len(addrs), 30):
            batch = ",".join(addrs[i:i + 30])
            data = get(f"{API}/tokens/v1/{chain}/{batch}")
            for p in data or []:
                pairs[p.get("pairAddress")] = p
            time.sleep(0.25)

    best = {}
    for p in pairs.values():
        if not p:
            continue
        key = (p.get("chainId"), (p.get("baseToken") or {}).get("address"))
        liq = (p.get("liquidity") or {}).get("usd") or 0
        if key not in best or liq > ((best[key].get("liquidity") or {}).get("usd") or 0):
            best[key] = p
    return list(best.values())


def analyze(p):
    liq = (p.get("liquidity") or {}).get("usd") or 0
    mcap = p.get("marketCap") or p.get("fdv") or 0
    vol = p.get("volume") or {}
    pc = p.get("priceChange") or {}
    tx = (p.get("txns") or {}).get("h1") or {}
    created = p.get("pairCreatedAt")
    if not created:
        return None

    age_h = (time.time() * 1000 - created) / 3_600_000
    if age_h < CFG["MIN_AGE_H"] or age_h > CFG["MAX_AGE_D"] * 24:
        return None
    if not (CFG["MIN_LIQ"] <= liq <= CFG["MAX_LIQ"]):
        return None
    if mcap and mcap > CFG["MAX_MCAP"]:
        return None

    ch1, ch6, ch24 = pc.get("h1") or 0, pc.get("h6") or 0, pc.get("h24") or 0
    if abs(ch1) > CFG["MAX_CH1H"] or ch6 > CFG["MAX_CH6H"] or ch24 > CFG["MAX_CH24H"]:
        return None

    buys, sells = tx.get("buys", 0), tx.get("sells", 0)
    n = buys + sells
    if n < CFG["MIN_TX_H1"]:
        return None
    buy_ratio = buys / n

    v1, v24 = vol.get("h1") or 0, vol.get("h24") or 0
    hours_base = max(min(age_h, 24) - 1, 1)
    baseline = max((v24 - v1) / hours_base, 1)
    spike = v1 / baseline

    score = 0
    score += 50 if spike >= 10 else 40 if spike >= 5 else 30 if spike >= 3 else 0
    score += 25 if abs(ch1) <= 3 else 15
    score += 25 if buy_ratio >= 0.65 else 15 if buy_ratio >= 0.58 else 0

    return score, {
        "spike": spike, "buy_ratio": buy_ratio, "ch1": ch1, "ch6": ch6, "ch24": ch24,
        "liq": liq, "mcap": mcap, "v1": v1, "age_h": age_h, "tx": n,
    }


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    cutoff = time.time() - 3 * 86400
    state = {k: v for k, v in state.items() if v > cutoff}
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def fmt(n):
    n = float(n or 0)
    if n >= 1e6:
        return f"{n/1e6:.2f}M"
    if n >= 1e3:
        return f"{n/1e3:.1f}K"
    return f"{n:.0f}"


def main():
    if os.environ.get("TEST") == "1":
        send("✅ رادار شت‌کوین وصل شد و کار می‌کنه. آلارم‌ها از این به بعد همین‌جا میان.")

    state = load_state()
    pairs = collect_pairs()
    print(f"scanned {len(pairs)} tokens")
    hits = []
    for p in pairs:
        res = analyze(p)
        if not res:
            continue
        score, d = res
        if score < CFG["MIN_SCORE"]:
            continue
        key = f"{p.get('chainId')}:{(p.get('baseToken') or {}).get('address')}"
        if time.time() - state.get(key, 0) < CFG["COOLDOWN_H"] * 3600:
            continue
        hits.append((score, key, p, d))

    hits.sort(key=lambda x: -x[0])
    for score, key, p, d in hits[:8]:
        b = p.get("baseToken") or {}
        msg = (
            f"🚨 تحرک مشکوک: {b.get('symbol')} ({b.get('name')})\n"
            f"شبکه: {p.get('chainId')} | امتیاز: {score}/100\n"
            f"حجم ۱ ساعت اخیر: {d['spike']:.1f} برابر حالت عادی (${fmt(d['v1'])})\n"
            f"خرید از کل تراکنش‌ها: {d['buy_ratio']*100:.0f}٪ ({d['tx']} تراکنش)\n"
            f"تغییر قیمت: ۱ساعت {d['ch1']:+.1f}٪ | ۶ساعت {d['ch6']:+.1f}٪ | ۲۴ساعت {d['ch24']:+.1f}٪\n"
            f"نقدینگی: ${fmt(d['liq'])} | مارکت‌کپ: ${fmt(d['mcap'])} | سن: {d['age_h']/24:.1f} روز\n"
            f"{p.get('url')}\n"
            f"⚠️ قبل از هر خرید، خودت بررسی کن (راگ‌پول/هانی‌پات ممکنه)."
        )
        send(msg)
        state[key] = time.time()
        time.sleep(1)

    save_state(state)
    print(f"alerts sent: {min(len(hits), 8)}")


if __name__ == "__main__":
    main()
