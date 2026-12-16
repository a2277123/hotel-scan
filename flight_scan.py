"""台北出發便宜機票掃描 → Telegram 推播(只用 Python 內建套件)

資料來源: SerpApi 的 Google Flights 日曆(免費方案每月 250 次)
需要的 GitHub Secrets: SERPAPI_KEY、TELEGRAM_BOT_TOKEN、TELEGRAM_CHAT_ID
"""
import json
import os
import statistics
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# ========== 想改條件,改這一區就好 ==========
ORIGIN = "TPE"

# 目的地機場: (名稱, 經濟艙來回「低於」多少台幣就通知)
ROUTES = {
    "BKK": ("曼谷", 9000),
    "ICN": ("首爾", 8000),
}

TRIP_DAYS = 5            # 去回相隔幾天(5 = 例如 5/1 去、5/6 回)
DAYS_AHEAD = 320         # 往後看幾天

# 不想出遊的期間(行程只要碰到其中一天就不查)
BLACKOUT = [(date(2027, 2, 15), date(2027, 4, 21))]

# 只查這些傳統航空: 華航 長榮 星宇 泰航 國泰 大韓 韓亞 新航 馬航 越航 日航 全日空 菲航
AIRLINES = "CI,BR,JX,TG,CX,KE,OZ,SQ,MH,VN,JL,NH,PR"

# 排除法會用到的廉航名單
BUDGET = ("IT,SL,FD,VZ,VJ,TR,D7,AK,XJ,DD,QZ,OD,3K,JQ,5J,Z2,UO,6E,"
          "7C,TW,LJ,BX,ZE,RS,YP,RF,MM,GK,JW,ZG")

BUSINESS_DISCOUNT = 0.15  # 商務艙比「平時低價」再便宜幾成才通知,0.15 = 便宜 15%
BUSINESS_MIN_SAMPLES = 40 # 至少有幾個日期的價格才開始判斷
REPEAT_DAYS = 7           # 同一張票幾天內不重複通知(再降 3% 以上除外)
DAILY_LIMIT = 8           # 每天最多查幾次(8 x 31 = 248,不超過免費額度)
# ============================================

WINDOW = 60               # 每次查詢涵蓋幾天的出發日
# 經濟艙的查法:有些組合 Google 會回空白,所以依序嘗試,找到能用的就記住
ECONOMY_WAYS = [
    ("指定航空", {"include_airlines": AIRLINES}),
    ("排除廉航", {"exclude_airlines": BUDGET}),
    ("主要航空", {"include_airlines": "CI,BR,JX,TG,CX,KE,OZ"}),
    ("三大聯盟", {"include_airlines": "STAR_ALLIANCE,SKYTEAM,ONEWORLD"}),
]
BUSINESS_WAY = ("指定航空", {"travel_class": "3", "include_airlines": AIRLINES})
CABINS = {"Y": "經濟艙", "C": "商務艙"}
STATE_FILE = Path(__file__).with_name("flight_state.json")
TAIPEI = timezone(timedelta(hours=8))


class ApiError(Exception):
    pass


class EmptyResult(ApiError):
    """查詢有成功、有扣額度,但沒有價格"""


def fetch_calendar(dest, way, start, end):
    key = os.environ.get("SERPAPI_KEY", "")
    if not key:
        raise SystemExit("沒有讀到 SERPAPI_KEY,請檢查 GitHub Secrets")
    q = urllib.parse.urlencode({
        "engine": "google_flights_calendar", "departure_id": ORIGIN, "arrival_id": dest,
        "type": "1", "round_trip_days": TRIP_DAYS, "no_cache": "true", **way, "currency": "TWD", "gl": "tw", "hl": "zh-tw",
        "date_range_start": start, "date_range_end": end, "api_key": key})
    try:
        with urllib.request.urlopen(f"https://serpapi.com/search?{q}", timeout=90) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("error", "")
        except Exception:
            msg = ""
        raise ApiError(f"HTTP {e.code} {msg}".replace(key, "***")[:200]) from None
    except Exception as e:       # 不印網址,避免 key 出現在公開紀錄
        raise ApiError(type(e).__name__) from None
    if "hasn't returned any results" in str(body.get("error")):
        raise EmptyResult("沒有價格")
    if body.get("error"):
        raise ApiError(str(body["error"]).replace(key, "***")[:200])
    got = body.get("search_parameters", {}).get("currency", "TWD")
    if got != "TWD":
        raise ApiError(f"回傳幣別是 {got},不是 TWD")
    if not body.get("prices"):
        raise EmptyResult("沒有價格")
    return body["prices"]


def query(dest, cabin, start, end, state, tries):
    """回傳 (價格, 用了哪種查法);經濟艙查到空白就換下一種"""
    if cabin == "C":
        state["used"][1] += 1
        try:
            return fetch_calendar(dest, BUSINESS_WAY[1], start, end), BUSINESS_WAY[0]
        except EmptyResult:
            raise
        except ApiError:
            state["used"][1] -= 1        # 失敗的查詢不扣額度
            raise
    eco = state["economy"]
    tried = []
    for _ in range(min(tries, len(ECONOMY_WAYS), DAILY_LIMIT - state["used"][1])):
        name, way = ECONOMY_WAYS[eco["way"]]
        state["used"][1] += 1
        try:
            rows = fetch_calendar(dest, way, start, end)
        except EmptyResult:
            tried.append(name)
            eco["miss"] += 1
            if not eco["works"] or eco["miss"] >= 3:   # 連續 3 次空白才放棄能用的查法
                eco.update(way=(eco["way"] + 1) % len(ECONOMY_WAYS), miss=0, works=False)
            continue
        except ApiError:
            state["used"][1] -= 1
            raise
        eco.update(miss=0, works=True)
        return rows, name
    raise EmptyResult("沒有價格(試過: " + "、".join(dict.fromkeys(tried)) + ")")


def trip_ok(dep, ret):
    return all(ret < start or dep > end for start, end in BLACKOUT)


def windows(today):
    """把可以出發的日期切成一段一段"""
    out = []
    for i in range(1, DAYS_AHEAD + 1):
        d = today + timedelta(days=i)
        if not trip_ok(d, d + timedelta(days=TRIP_DAYS)):
            continue
        if out and out[-1][1] == d - timedelta(days=1) and (d - out[-1][0]).days < WINDOW:
            out[-1][1] = d
        else:
            out.append([d, d])
    return out


def choose_tasks(today, state, count):
    """最久沒查的先查"""
    tasks = [(f"{dest}|{cabin}|{i}", dest, cabin, a, b)
             for i, (a, b) in enumerate(windows(today))
             for cabin in CABINS for dest in ROUTES]
    return sorted(tasks, key=lambda t: state["last"].get(t[0], ""))[:count]


def usual_low(prices):
    """平時低價 = 所有日期價格中,便宜的那四分之一的分界"""
    return statistics.quantiles(prices, n=4)[0]


def find_deals(dest, cabin, offers, known):
    if cabin == "Y":
        return [o for o in offers if o[2] < ROUTES[dest][1]], None
    if len(known) < BUSINESS_MIN_SAMPLES:
        return [], None
    usual = usual_low(list(known.values()))
    return [o for o in offers if o[2] <= usual * (1 - BUSINESS_DISCOUNT)], usual


def not_yet_sent(dest, cabin, deals, sent, today):
    out = []
    for o in deals:
        old = sent.get(f"{dest}|{cabin}|{o[0]}")
        if old and (today - date.fromisoformat(old[0])).days < REPEAT_DAYS \
                and o[2] > old[1] * 0.97:
            continue
        out.append(o)
    return sorted(out, key=lambda o: o[2])


def link(dest, cabin, o):
    q = f"Flights from {ORIGIN} to {dest} on {o[0]} through {o[1]}"
    if cabin == "C":
        q += " business class"
    return "https://www.google.com/travel/flights?" + urllib.parse.urlencode({"q": q})


def deal_message(dest, cabin, deals, usual):
    icon = "✈️" if cabin == "Y" else "💺"
    lines = [f"🔥 {icon} {ROUTES[dest][0]} {CABINS[cabin]}來回 NT${deals[0][2]:,} 起"]
    if usual:
        off = round((1 - deals[0][2] / usual) * 100)
        lines.append(f"平時低價約 NT${usual:,.0f},便宜 {off}%")
    lines.append("")
    lines += [f"・{o[0]} → {o[1]}  NT${o[2]:,}" for o in deals[:8]]
    if len(deals) > 8:
        lines.append(f"…另外還有 {len(deals) - 8} 個日期")
    lines += ["", "最便宜那天:", link(dest, cabin, deals[0]), "",
              "⚠️ 下單前請確認現價與託運行李額度"]
    return "\n".join(lines)


def send(text):
    data = urllib.parse.urlencode({
        "chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text,
        "disable_web_page_preview": "true"}).encode()
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage"
    try:
        with urllib.request.urlopen(url, data, timeout=30) as r:
            r.read()
    except Exception as e:
        raise SystemExit(f"Telegram 傳送失敗: {type(e).__name__} "
                         f"{getattr(e, 'code', '')}") from None


def load_state():
    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text("utf-8"))
        if state.get("version") == 2:    # 舊版升級: 經濟艙重查,補算上次空白用掉的 2 次
            state["version"] = 3
            state["last"] = {k: v for k, v in state["last"].items() if "|C|" in k}
            state["used"][1] = min(DAILY_LIMIT, state["used"][1] + 2)
            state["economy"] = {"way": 0, "miss": 0, "works": False}
        if state.get("version") == 3:
            return state
    return {"version": 3, "last": {}, "prices": {}, "sent": {}, "used": ["", 0],
            "economy": {"way": 0, "miss": 0, "works": False}}


def main():
    now = datetime.now(TAIPEI)
    today, manual = now.date(), os.environ.get("MANUAL") == "1"
    state = load_state()
    if state["used"][0] != today.isoformat():
        state["used"] = [today.isoformat(), 0]
    room = DAILY_LIMIT - state["used"][1]
    tasks = choose_tasks(today, state, max(0, min(4 if manual else 1, room)))

    report, failed = ["📋 機票掃描測試"], 0
    if not tasks:
        report.append(f"今天的 {DAILY_LIMIT} 次額度已用完,明天會自動繼續")
    for task_key, dest, cabin, start, end in tasks:
        label = f"{ROUTES[dest][0]} {CABINS[cabin]} {start:%m/%d}–{end:%m/%d}"
        if state["used"][1] >= DAILY_LIMIT:
            break
        state["last"][task_key] = now.isoformat()
        try:
            rows, way = query(dest, cabin, start, end, state, 4 if manual else 1)
        except EmptyResult as e:
            report.append(f"⚠️ {label}: {e}")
            continue
        except ApiError as e:
            failed += 1
            report.append(f"❌ {label}: {e}")
            continue
        offers = []
        for r in rows:
            dep, ret, price = r.get("outbound_date"), r.get("return_date"), r.get("price")
            if dep and ret and price and \
                    trip_ok(date.fromisoformat(dep), date.fromisoformat(ret)):
                offers.append((dep, ret, round(price)))

        known = state["prices"].setdefault(f"{dest}|{cabin}", {})
        for o in offers:
            known[o[0]] = o[2]
        for d in [d for d in known if d <= today.isoformat()]:
            del known[d]

        deals, usual = find_deals(dest, cabin, offers, known)
        deals = not_yet_sent(dest, cabin, deals, state["sent"], today)
        if offers:
            low = min(offers, key=lambda o: o[2])
            report.append(f"✅ {label}: {len(offers)} 個日期,最低 NT${low[2]:,}({low[0]} 出發)"
                          + (f"[{way}]" if cabin == "Y" else ""))
        else:
            report.append(f"⚠️ {label}: 0 個日期")
        if deals:
            send(deal_message(dest, cabin, deals, usual))
            for o in deals:
                state["sent"][f"{dest}|{cabin}|{o[0]}"] = [today.isoformat(), o[2]]

    old = (today - timedelta(days=30)).isoformat()
    state["sent"] = {k: v for k, v in state["sent"].items() if v[0] >= old}
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=0), "utf-8")

    report.append(f"今天已用 {state['used'][1]}/{DAILY_LIMIT} 次")
    print("\n".join(report))
    if manual:
        send("\n".join(report))
    if tasks and failed == len(tasks):
        raise SystemExit("這次查詢全部失敗")


if __name__ == "__main__":
    main()
