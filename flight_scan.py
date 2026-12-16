"""台北出發便宜機票掃描 → Telegram 推播(只用 Python 內建套件)

需要的 GitHub Secrets:
  TRAVELPAYOUTS_TOKEN、TELEGRAM_BOT_TOKEN、TELEGRAM_CHAT_ID
"""
import json
import os
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# ========== 想改條件,改這一區就好 ==========
ORIGIN = "TPE"

# 目的地代碼: (名稱, 經濟艙來回「低於」多少台幣就通知)
ROUTES = {
    "BKK": ("曼谷", 9000),
    "SEL": ("首爾", 8000),
}

# 不想出遊的期間(行程只要碰到其中一天就不通知)
BLACKOUT = [(date(2027, 2, 15), date(2027, 4, 21))]

MONTHS_AHEAD = 11        # 往後看幾個月

# 經濟艙只收這些傳統航空(廉航不在名單內就不會通知)
FULL_SERVICE = {
    "CI": "華航", "BR": "長榮", "JX": "星宇", "TG": "泰航", "CX": "國泰",
    "KE": "大韓", "OZ": "韓亞", "SQ": "新航", "MH": "馬航", "VN": "越航",
    "JL": "日航", "NH": "全日空", "PR": "菲航",
}

BUSINESS_DISCOUNT = 0.20   # 商務艙比平時(中位數)便宜幾成才通知,0.20 = 便宜 20%
BUSINESS_MIN_SAMPLES = 10  # 累積幾筆價格後才開始判斷
HISTORY_DAYS = 30          # 用最近幾天的價格當「平時」
REPEAT_DAYS = 7            # 同一張票幾天內不重複通知(再降 3% 以上除外)
# ============================================

API = "https://api.travelpayouts.com"
MARKETS = ["", "tw"]       # "" = API 預設資料來源;兩邊都查再合併
CURRENCY = "twd"
STATE_FILE = Path(__file__).with_name("flight_state.json")
TAIPEI = timezone(timedelta(hours=8))


class ApiError(Exception):
    pass


def api_get(path, params):
    params = {k: v for k, v in params.items() if v != ""}
    req = urllib.request.Request(
        f"{API}{path}?{urllib.parse.urlencode(params)}",
        headers={"X-Access-Token": os.environ["TRAVELPAYOUTS_TOKEN"],
                 "Accept": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = json.load(r)
            break
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            raise ApiError(f"HTTP {e.code}") from None
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            raise ApiError(type(e).__name__) from None
    if not body.get("success"):
        raise ApiError(str(body.get("error"))[:200])
    got = str(body.get("currency") or CURRENCY).lower()
    if got != CURRENCY:      # 幣別不對就不能拿來比價
        raise ApiError(f"回傳幣別是 {got},不是 {CURRENCY}")
    return body.get("data") or []


def month_list(today):
    y, m, out = today.year, today.month, []
    for _ in range(MONTHS_AHEAD + 1):
        out.append(date(y, m, 1))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def trip_ok(dep, ret, today):
    """已出發、沒有回程、或碰到排除期間的都不要"""
    if dep < today or ret < dep:
        return False
    return all(ret < start or dep > end for start, end in BLACKOUT)


def to_date(s):
    return date.fromisoformat(s[:10]) if s else None


def scan_economy(dest, today, log):
    months, found = month_list(today), {}
    for i, m in enumerate(months):
        for back in months[i:i + 2]:          # 當月或隔月回程
            for market in MARKETS:
                log["calls"] += 1
                try:
                    rows = api_get("/aviasales/v3/prices_for_dates", {
                        "origin": ORIGIN, "destination": dest,
                        "departure_at": f"{m:%Y-%m}", "return_at": f"{back:%Y-%m}",
                        "one_way": "false", "sorting": "price", "limit": 1000,
                        "currency": CURRENCY, "market": market})
                except ApiError as e:
                    log["errors"].append(f"經濟艙 {dest} {m:%Y-%m} [{market or '預設'}]: {e}")
                    continue
                for r in rows:
                    dep, ret = to_date(r.get("departure_at")), to_date(r.get("return_at"))
                    if not dep or not ret or not trip_ok(dep, ret, today):
                        continue
                    if r.get("airline") not in FULL_SERVICE:
                        continue
                    offer = {"cabin": "Y", "dest": dest, "dep": dep, "ret": ret,
                             "price": round(r["price"]), "airline": r["airline"],
                             "stops": max(r.get("transfers") or 0,
                                          r.get("return_transfers") or 0)}
                    key = offer_key(offer)
                    if key not in found or offer["price"] < found[key]["price"]:
                        found[key] = offer
    return list(found.values())


def scan_business(dest, today, log):
    found = {}
    for m in month_list(today):
        for market in MARKETS:
            log["calls"] += 1
            try:
                rows = api_get("/aviasales/v3/get_latest_prices", {
                    "origin": ORIGIN, "destination": dest, "period_type": "month",
                    "beginning_of_period": m.isoformat(), "one_way": "false",
                    "trip_class": 1, "sorting": "price", "limit": 100,
                    "currency": CURRENCY, "market": market})
            except ApiError as e:
                log["errors"].append(f"商務艙 {dest} {m:%Y-%m} [{market or '預設'}]: {e}")
                continue
            for r in rows:
                dep, ret = to_date(r.get("depart_date")), to_date(r.get("return_date"))
                if r.get("trip_class") != 1 or not dep or not ret:
                    continue
                if not trip_ok(dep, ret, today):
                    continue
                offer = {"cabin": "C", "dest": dest, "dep": dep, "ret": ret,
                         "price": round(r["value"]), "airline": "",
                         "stops": r.get("number_of_changes") or 0}
                key = offer_key(offer)
                if key not in found or offer["price"] < found[key]["price"]:
                    found[key] = offer
    return list(found.values())


def offer_key(o):
    return (f"{o['cabin']}|{o['dest']}|{o['dep']}|{o['ret']}|{o['airline']}|"
            f"{'direct' if o['stops'] == 0 else 'stop'}")


def update_history(history, offers, today):
    """記下商務艙價格;同一張票同價格只記一次"""
    cutoff = (today - timedelta(days=HISTORY_DAYS)).isoformat()
    for group in list(history):
        history[group] = [h for h in history[group] if h[0] >= cutoff]
    for o in offers:
        rows = history.setdefault(business_group(o), [])
        key = offer_key(o)
        if not any(h[1] == key and h[2] == o["price"] for h in rows):
            rows.append([today.isoformat(), key, o["price"]])


def business_group(o):
    return f"{o['dest']}|{'direct' if o['stops'] == 0 else 'stop'}"


def pick_deals(economy, business, history):
    deals = []
    for o in economy:
        if o["price"] < ROUTES[o["dest"]][1]:
            deals.append(o)
    for o in business:
        prices = [h[2] for h in history.get(business_group(o), [])]
        if len(prices) < BUSINESS_MIN_SAMPLES:
            continue
        usual = statistics.median(prices)
        if o["price"] <= usual * (1 - BUSINESS_DISCOUNT):
            deals.append({**o, "usual": round(usual)})
    return sorted(deals, key=lambda o: (o["cabin"], o["price"]))


def not_yet_sent(deals, sent, today):
    out = []
    for o in deals:
        old = sent.get(offer_key(o))
        if old:
            recent = (today - date.fromisoformat(old[0])).days < REPEAT_DAYS
            if recent and o["price"] > old[1] * 0.97:
                continue
        out.append(o)
    return out


def google_link(o):
    q = f"Flights from {ORIGIN} to {o['dest']} on {o['dep']} through {o['ret']}"
    if o["cabin"] == "C":
        q += " business class"
    return "https://www.google.com/travel/flights?" + urllib.parse.urlencode({"q": q})


def describe(o):
    name = ROUTES[o["dest"]][0]
    stops = "直飛" if o["stops"] == 0 else f"轉機 {o['stops']} 次"
    if o["cabin"] == "Y":
        head = f"✈️ {name} 經濟艙來回 NT${o['price']:,}"
        info = f"{FULL_SERVICE[o['airline']]}・{stops}"
    else:
        off = round((1 - o["price"] / o["usual"]) * 100)
        head = f"💺 {name} 商務艙來回 NT${o['price']:,}"
        info = f"比平時 NT${o['usual']:,} 便宜 {off}%・{stops}・航空公司請點連結確認"
    return f"{head}\n{o['dep']} → {o['ret']}\n{info}\n{google_link(o)}"


def send(text):
    data = urllib.parse.urlencode({
        "chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text,
        "disable_web_page_preview": "true"}).encode()
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage"
    try:
        with urllib.request.urlopen(url, data, timeout=30) as r:
            r.read()
    except Exception as e:       # 不印網址,避免 token 出現在公開紀錄
        code = getattr(e, "code", "")
        raise SystemExit(f"Telegram 傳送失敗: {type(e).__name__} {code}") from None


def summary(economy, business, history, log):
    lines = ["✅ 機票掃描測試"]
    for dest, (name, limit) in ROUTES.items():
        eco = [o for o in economy if o["dest"] == dest]
        biz = [o for o in business if o["dest"] == dest]
        low = f",最低 NT${min(o['price'] for o in eco):,}" if eco else ""
        lines.append(f"{name} 經濟艙(傳統航空): {len(eco)} 筆{low}(門檻 {limit:,})")
        low = f",最低 NT${min(o['price'] for o in biz):,}" if biz else ""
        n = [len(history.get(f"{dest}|{k}", [])) for k in ("direct", "stop")]
        lines.append(f"{name} 商務艙: {len(biz)} 筆{low}(已累積 直飛 {n[0]}/轉機 {n[1]} 筆,"
                     f"各滿 {BUSINESS_MIN_SAMPLES} 筆開始判斷)")
    lines.append(f"查詢 {log['calls']} 次,失敗 {len(log['errors'])} 次")
    if log["errors"]:
        lines.append("第一個錯誤: " + log["errors"][0])
    return "\n".join(lines)


def main():
    today = datetime.now(TAIPEI).date()
    state = json.loads(STATE_FILE.read_text("utf-8")) if STATE_FILE.exists() else {}
    history, sent = state.setdefault("history", {}), state.setdefault("sent", {})
    log = {"calls": 0, "errors": []}

    economy, business = [], []
    for dest in ROUTES:
        economy += scan_economy(dest, today, log)
        business += scan_business(dest, today, log)

    update_history(history, business, today)
    deals = not_yet_sent(pick_deals(economy, business, history), sent, today)

    report = summary(economy, business, history, log)
    print(report)
    for e in log["errors"]:
        print("  -", e)
    if os.environ.get("MANUAL") == "1":
        send(report)

    if deals:
        top = deals[:10]
        more = f"\n\n另外還有 {len(deals) - 10} 筆符合" if len(deals) > 10 else ""
        send("🔥 便宜機票\n\n" + "\n\n".join(describe(o) for o in top) + more +
             "\n\n⚠️ 這是近期查到的價格,下單前請確認現價與託運行李額度")
        for o in deals:
            sent[offer_key(o)] = [today.isoformat(), o["price"]]

    old = (today - timedelta(days=30)).isoformat()
    state["sent"] = {k: v for k, v in sent.items() if v[0] >= old}
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=0), "utf-8")

    if len(log["errors"]) == log["calls"]:
        raise SystemExit("所有查詢都失敗,請檢查 TRAVELPAYOUTS_TOKEN")


if __name__ == "__main__":
    main()
