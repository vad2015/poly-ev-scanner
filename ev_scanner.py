import os, re, json, time, math, requests
from datetime import datetime, timezone

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
COINS = [("BTC", "bitcoin"), ("ETH", "ethereum")]

BANKROLL_USD = 200.0
MIN_EDGE_SHORT_PCT = 6.0
MIN_EDGE_LONG_PCT = 10.0
MIN_EV_PCT = 12.0
KELLY_FRACTION = 0.25
ALERT_COOLDOWN_SEC = 7200
HISTORY_FILE = "sent_ev_alerts.json"

TG_URL = "https://" + "api." + "telegram." + "org"
CLOB_URL = "https://" + "clob." + "polymarket." + "com"
GAMMA_URL = "https://" + "gamma-api." + "polymarket." + "com"
DERIBIT_URL = "https://" + "www." + "deribit." + "com/api/v2/public"
PM_EVENT_BASE = "https://" + "polymarket." + "com/event/"

def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

def calc_one_touch_prob(spot, barrier, iv, years):
    if years <= 0 or iv <= 0 or spot <= 0 or barrier <= 0:
        return 0.0
    if spot == barrier:
        return 1.0
    s_t = iv * math.sqrt(years)
    mu = -0.5 * (iv ** 2)
    if barrier > spot:
        d1 = (math.log(spot / barrier) + mu * years) / s_t
        d2 = (math.log(spot / barrier) - mu * years) / s_t
    else:
        d1 = (math.log(barrier / spot) - mu * years) / s_t
        d2 = (math.log(barrier / spot) + mu * years) / s_t
    prob = norm_cdf(d1) + ((barrier / spot) ** (-1.0)) * norm_cdf(d2)
    return max(0.01, min(0.98, prob))

def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_history(history):
    now = time.time()
    cleaned = {k: v for k, v in history.items() if now - v < 86400}
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(cleaned, f, indent=2)

def send_telegram(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"{TG_URL}/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    try:
        requests.post(url, json=payload, timeout=10).raise_for_status()
    except Exception as e:
        print(f"Telegram Error: {e}")

def get_clob_best_ask(token_id):
    try:
        r = requests.get(f"{CLOB_URL}/book", params={"token_id": token_id}, timeout=5).json()
        asks = r.get("asks", [])
        if asks:
            asks.sort(key=lambda x: float(x["price"]))
            return float(asks[0]["price"])
    except Exception:
        pass
    return None

def get_all_deribit_options(coin):
    try:
        r = requests.get(f"{DERIBIT_URL}/get_book_summary_by_currency", params={"currency": coin, "kind": "option"}, timeout=10).json()
    except Exception as e:
        print(f"Deribit Error {coin}: {e}")
        return {}, 0.0
    expirations, spot = {}, 0.0
    for item in r.get("result", []):
        parts = item.get("instrument_name", "").split("-")
        if len(parts) != 4 or parts[3] != "C":
            continue
        exp_str, strike = parts[1], float(parts[2])
        bid, ask = float(item.get("bid_price") or 0), float(item.get("ask_price") or 0)
        mark_iv = float(item.get("mark_iv") or 0) / 100.0
        spot = float(item.get("underlying_price") or spot)
        if bid > 0 and ask > 0 and spot > 0:
            expirations.setdefault(exp_str, {})[strike] = {"mid": ((bid + ask) / 2.0) * spot, "iv": mark_iv if mark_iv > 0 else 0.55}
    return expirations, spot

def find_closest_expiry(exp_keys, target_dt):
    best_exp, min_diff = None, 999999
    for exp in exp_keys:
        try:
            exp_dt = datetime.strptime(exp, "%d%b%y").replace(tzinfo=timezone.utc)
            diff = abs((exp_dt - target_dt).days)
            if diff < min_diff:
                min_diff, best_exp = diff, exp
        except Exception:
            continue
    return best_exp, min_diff

def calc_kelly_bet(fair_prob, price):
    if price <= 0 or price >= 1:
        return 0.0
    b = (1.0 - price) / price
    kelly_f = (b * fair_prob - (1.0 - fair_prob)) / b
    return min(round(BANKROLL_USD * max(0.0, kelly_f) * KELLY_FRACTION, 2), round(BANKROLL_USD * 0.25, 2))

def fetch_active_coin_events(pm_name):
    events, seen = [], set()
    for offset in range(0, 500, 100):
        try:
            resp = requests.get(f"{GAMMA_URL}/events", params={"active": "true", "closed": "false", "tag_slug": "crypto", "limit": 100, "offset": offset}, timeout=10)
            resp.raise_for_status()
            batch = resp.json()
        except Exception:
            break
        if not batch:
            break
        for ev in batch:
            slug, title = ev.get("slug", ""), ev.get("title", "").lower()
            if slug not in seen and pm_name in title and any(k in title for k in ["above", "hit", "reach"]):
                seen.add(slug)
                events.append(ev)
    return events

def parse_event_markets(ev, now_utc):
    slug, title = ev.get("slug", ""), ev.get("title", "").lower()
    is_ot = any(k in title for k in ["hit", "reach"])
    try:
        end_dt = datetime.fromisoformat(ev.get("endDate", "").replace("Z", "+00:00"))
    except Exception:
        return []
    secs = max(0, (end_dt - now_utc).total_seconds())
    days = int(secs // 86400)
    horizon = "Денний" if days == 0 else ("Тижневий" if days <= 7 else ("Місячний" if days <= 35 else "Річний"))
    markets = []
    for m in ev.get("markets", []):
        if m.get("closed"):
            continue
        q = m.get("question", "")
        match = re.search(r"(?:reach|hit|dip to)\s*\$?([\d,.]+)" if is_ot else r"above\s*\$?([\d,.]+)", q, re.IGNORECASE)
        if not match:
            continue
        strike = float(match.group(1).replace(",", ""))
        try:
            ids = json.loads(m.get("clobTokenIds", "[]"))
        except Exception:
            continue
        if len(ids) < 2:
            continue
        y_ask, n_ask = get_clob_best_ask(ids[0]), get_clob_best_ask(ids[1])
        if y_ask and n_ask:
            markets.append({"slug": slug, "question": q, "strike": strike, "yes_ask": y_ask, "no_ask": n_ask, "ot": is_ot, "end_dt": end_dt, "secs": secs, "days": days, "horizon": horizon})
    return markets

def evaluate_and_alert(coin, spot, exp_code, pm, chain, history):
    strikes = sorted(chain.keys())
    t = pm["strike"]
    if t not in strikes:
        return False
    idx = strikes.index(t)
    if idx == 0 or idx == len(strikes) - 1:
        return False
    if pm["ot"]:
        fair_yes = calc_one_touch_prob(spot, t, chain[t]["iv"], pm["secs"] / (365.0 * 86400.0))
    else:
        k_l, k_h = strikes[idx - 1], strikes[idx + 1]
        fair_yes = max(0.005, min(0.995, (chain[k_l]["mid"] - chain[k_h]["mid"]) / (k_h - k_l)))
    fair_no = 1.0 - fair_yes
    min_edge = MIN_EDGE_LONG_PCT if pm["days"] > 14 else MIN_EDGE_SHORT_PCT
    now, updated = time.time(), False
    url = f"{PM_EVENT_BASE}{pm['slug']}"
    for side, fp, ap in [("YES", fair_yes, pm["yes_ask"]), ("NO", fair_no, pm["no_ask"])]:
        edge = (fp - ap) * 100
        ev = ((fp / ap) - 1.0) * 100 if ap > 0 else 0
        if edge >= min_edge and ev >= MIN_EV_PCT and 0.05 <= ap <= 0.90:
            key = f"EV_{coin}_{side}_{t}_{exp_code}_{pm['horizon']}"
            if now - history.get(key, 0) > ALERT_COOLDOWN_SEC:
                bet = calc_kelly_bet(fp, ap)
                shares = int(bet / ap)
                emoji = "🟢" if side == "YES" else "🔴"
                send_telegram(f"🎯 <b>+EV СИГНАЛ {coin} (Спот: ${spot:,.2f})</b>\n⏱ {pm['horizon']} (~{pm['days']} дн. | IV {chain[t]['iv']*100:.1f}%)\n📌 {pm['question']}\n\n{emoji} <b>КУПИТИ {side}</b> по <b>${ap:.3f}</b> ({ap*100:.1f}%)\n📊 Оцінка Deribit: <b>{fp*100:.1f}%</b> (+{edge:.1f}%)\n📈 +EV: <b>+{ev:.1f}%</b> | Ставка (¼ Келлі): <b>${bet:.2f}</b> (~{shares} акцій)\n🔗 <a href='{url}'>Відкрити подію на Polymarket</a>")
                history[key], updated = now, True
    return updated

def main():
    now_utc = datetime.now(timezone.utc)
    hist, any_upd = load_history(), False
    for coin, pm_name in COINS:
        exps, spot = get_all_deribit_options(coin)
        if not exps:
            continue
        events = fetch_active_coin_events(pm_name)
        print(f"[{coin}] Spot=${spot:,.2f} | Deribit exp={len(exps)} | PM events={len(events)}")
        for ev in events:
            for pm in parse_event_markets(ev, now_utc):
                b_exp, diff = find_closest_expiry(exps.keys(), pm["end_dt"])
                if b_exp and diff <= max(3, int(pm["days"] * 0.20)):
                    if evaluate_and_alert(coin, spot, b_exp, pm, exps[b_exp], hist):
                        any_upd = True
    if any_upd:
        save_history(hist)
    print("EV scan complete.")

if __name__ == "__main__":
    main()
