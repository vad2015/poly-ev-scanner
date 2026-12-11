import os, re, json, time, requests
from datetime import datetime, timezone

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

COINS = [("BTC", "bitcoin"), ("ETH", "ethereum")]

BANKROLL_USD = 200.0          # Ваш загальний банк на Polymarket ($)
MIN_EDGE_SHORT_PCT = 6.0      # Мін. перевага (%) для денних та тижневих ринків (до 14 днів)
MIN_EDGE_LONG_PCT = 10.0      # Мін. перевага (%) для місячних та річних ринків (понад 14 днів)
MIN_EV_PCT = 12.0             # Мінімальне позитивне очікування (+EV) у %
KELLY_FRACTION = 0.25         # Чверть Келлі (захист банку)
ALERT_COOLDOWN_SEC = 7200     # Пауза 2 години перед повторним сигналом на той самий рівень
HISTORY_FILE = "sent_ev_alerts.json"

TG_URL = "https://" + "api." + "telegram." + "org"
CLOB_URL = "https://" + "clob." + "polymarket." + "com"
GAMMA_URL = "https://" + "gamma-api." + "polymarket." + "com"
DERIBIT_URL = "https://" + "www." + "deribit." + "com/api/v2/public"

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
        print("Missing TELEGRAM_TOKEN or TELEGRAM_CHAT_ID")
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

    expirations = {}
    spot = 0.0
    for item in r.get("result", []):
        sym = item.get("instrument_name", "")
        parts = sym.split("-")
        if len(parts) != 4 or parts[3] != "C":
            continue
        exp_str, strike = parts[1], float(parts[2])
        bid = float(item.get("bid_price") or 0)
        ask = float(item.get("ask_price") or 0)
        spot = float(item.get("underlying_price") or spot)
        if bid > 0 and ask > 0 and spot > 0:
            expirations.setdefault(exp_str, {})[strike] = ((bid + ask) / 2.0) * spot
    return expirations, spot

def find_closest_expiry(expirations_keys, target_dt):
    best_exp, min_diff = None, 999999
    for exp in expirations_keys:
        try:
            exp_dt = datetime.strptime(exp, "%d%b%y").replace(tzinfo=timezone.utc)
            diff = abs((exp_dt - target_dt).days)
            if diff < min_diff:
                min_diff = diff
                best_exp = exp
        except Exception:
            continue
    return best_exp, min_diff

def calc_kelly_bet(fair_prob, price):
    if price <= 0 or price >= 1:
        return 0.0
    b = (1.0 - price) / price
    q = 1.0 - fair_prob
    kelly_f = (b * fair_prob - q) / b
    bet = BANKROLL_USD * max(0.0, kelly_f) * KELLY_FRACTION
    return min(round(bet, 2), round(BANKROLL_USD * 0.25, 2))

def fetch_active_coin_events(pm_name):
    """Автоматично шукає всі денні, тижневі, місячні та річні цінові події для монети."""
    events = []
    seen_slugs = set()
    for offset in:
        try:
            resp = requests.get(
                f"{GAMMA_URL}/events",
                params={"active": "true", "closed": "false", "tag_slug": "crypto", "limit": 100, "offset": offset},
                timeout=10
            )
            resp.raise_for_status()
            batch = resp.json()
        except Exception as e:
            print(f"Gamma Error: {e}")
            break
        if not batch:
            break
        for ev in batch:
            slug = ev.get("slug", "")
            title = ev.get("title", "").lower()
            if slug in seen_slugs or pm_name not in title:
                continue
            if any(k in title for k in ["above", "hit", "reach"]):
                seen_slugs.add(slug)
                events.append(ev)
    return events

def parse_event_markets(ev, now_utc):
    title = ev.get("title", "").lower()
    is_one_touch = any(k in title for k in ["hit", "reach"])
    end_str = ev.get("endDate", "")
    try:
        end_dt = datetime.fromisoformat(end_str.replace("Z", "+00:00"))
    except Exception:
        return []

    days_left = max(0, (end_dt - now_utc).days)
    if days_left == 0:
        horizon = "Денний"
    elif days_left <= 7:
        horizon = "Тижневий"
    elif days_left <= 35:
        horizon = "Місячний"
    else:
        horizon = "Річний / Довгостроковий"

    markets = []
    for m in ev.get("markets", []):
        if m.get("closed"):
            continue
        q = m.get("question", "")
        if is_one_touch:
            match = re.search(r"(?:reach|hit|dip to)\s*\$?([\d,.]+)", q, re.IGNORECASE)
        else:
            match = re.search(r"above\s*\$?([\d,.]+)", q, re.IGNORECASE)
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
            markets.append({
                "question": q,
                "strike": strike,
                "yes_ask": y_ask,
                "no_ask": n_ask,
                "one_touch": is_one_touch,
                "end_dt": end_dt,
                "days_left": days_left,
                "horizon": horizon
            })
    return markets

def evaluate_and_alert(coin, spot, exp_code, pm, mids, history):
    strikes = sorted(mids.keys())
    t = pm["strike"]
    if t not in strikes:
        return False
    idx = strikes.index(t)
    if idx == 0 or idx == len(strikes) - 1:
        return False

    k_low, k_high = strikes[idx - 1], strikes[idx + 1]
    prob_above = (mids[k_low] - mids[k_high]) / (k_high - k_low)
    prob_above = max(0.005, min(0.995, prob_above))

    if pm["one_touch"]:
        fair_yes = min(0.98, prob_above * 2.0) if t >= spot else min(0.98, (1.0 - prob_above) * 2.0)
    else:
        fair_yes = prob_above

    fair_no = 1.0 - fair_yes
    min_edge = MIN_EDGE_LONG_PCT if pm["days_left"] > 14 else MIN_EDGE_SHORT_PCT
    now, updated = time.time(), False

    for side, fair_p, ask_p in [("YES", fair_yes, pm["yes_ask"]), ("NO", fair_no, pm["no_ask"])]:
        edge = (fair_p - ask_p) * 100
        ev = ((fair_p / ask_p) - 1.0) * 100 if ask_p > 0 else 0
        if edge >= min_edge and ev >= MIN_EV_PCT and 0.05 <= ask_p <= 0.90:
            key = f"EV_{coin}_{side}_{t}_{exp_code}_{pm['horizon']}"
            if now - history.get(key, 0) > ALERT_COOLDOWN_SEC:
                bet = calc_kelly_bet(fair_p, ask_p)
                shares = int(bet / ask_p)
                emoji = "🟢" if side == "YES" else "🔴"
                send_telegram(
                    f"🎯 <b>+EV СИГНАЛ {coin} (Спот: ${spot:,.2f})</b>\n"
                    f"⏱ Горизонт: <b>{pm['horizon']}</b> (~{pm['days_left']} дн. | експ. Deribit {exp_code})\n"
                    f"📌 {pm['question']}\n\n"
                    f"{emoji} <b>Дія: КУПИТИ {side}</b> по <b>${ask_p:.3f}</b> ({ask_p*100:.1f}%)\n"
                    f"📊 <b>Справедлива оцінка Deribit:</b> <b>{fair_p*100:.1f}%</b> (Перевага: <b>+{edge:.1f}%</b>)\n"
                    f"📈 <b>Очікувана дохідність (+EV):</b> <b>+{ev:.1f}%</b>\n"
                    f"💰 <b>Рекомендована ставка (¼ Келлі):</b> <b>${bet:.2f}</b> (~{shares} акцій)"
                )
                history[key] = now
                updated = True
    return updated

def main():
    now_utc = datetime.now(timezone.utc)
    hist = load_history()
    any_updated = False

    for coin, pm_name in COINS:
        expirations, spot = get_all_deribit_options(coin)
        if not expirations:
            continue
        events = fetch_active_coin_events(pm_name)
        print(f"[{coin}] Spot=${spot:,.2f} | Deribit exp={len(expirations)} | PM events={len(events)}")

        for ev in events:
            markets = parse_event_markets(ev, now_utc)
            for pm in markets:
                best_exp, diff_days = find_closest_expiry(expirations.keys(), pm["end_dt"])
                # Допускаємо розбіжність дати експірації не більше ніж 15% від терміну до кінця події (або 2 дні для коротких)
                max_allowed_diff = max(2, int(pm["days_left"] * 0.15))
                if best_exp and diff_days <= max_allowed_diff:
                    if evaluate_and_alert(coin, spot, best_exp, pm, expirations[best_exp], hist):
                        any_updated = True

    if any_updated:
        save_history(hist)
    print("Multi-timeframe EV scan complete.")

if __name__ == "__main__":
    main()
