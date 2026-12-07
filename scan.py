import json, os, re, statistics, time, urllib.parse, urllib.request
from html import unescape

# ===== 設定區 =====
COUNTRIES = [
    "China", "Thailand", "Vietnam", "Japan", "South Korea",
    "Malaysia", "Indonesia", "Hong Kong", "Macau", "Taiwan",
]
LAST_DROP = 0.6        # 點數 <= 該飯店上一次紀錄 x 0.6 就警報(降 40% 以上)
POINTS_DROP = 0.6      # 點數 <= 該飯店歷史中位數 x 0.6 就警報
RATE_LAST_DROP = 0.5   # 房價 <= 該飯店上一次紀錄 x 0.5 就警報(降 50% 以上)
RATE_DROP = 0.5        # 房價 <= 該飯店歷史中位數 x 0.5 就警報
MIN_SAMPLES = 3        # 歷史至少幾筆,中位數規則才啟用
MAX_SAMPLES = 100
SLEEP_BETWEEN = 3      # 每抓完一個國家休息幾秒
# ==================

BASE = "https://www.ustatz.com"
HISTORY = "history.json"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"}
CARD = re.compile(r'<div id="([A-Za-z0-9]+)" class="card" rate="([^"]*)"\s+points=(-?\d+)')


def fetch(country):
    url = f"{BASE}/hotelGroups/{urllib.parse.quote(country)}"
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def parse(html, country):
    ms = list(CARD.finditer(html))
    hotels = []
    for i, m in enumerate(ms):
        end = ms[i + 1].start() if i + 1 < len(ms) else len(html)
        seg = html[m.end():end]
        link = re.search(r'href="(/hotelGroups/[^/"]+/(\w+)\?hotelcode=[^"]+)"', seg)
        name = re.search(r"<h6>(.*?)</h6>", seg, re.S)
        cur = re.search(r"\$[\d.,]+\s*([A-Z]{3})", seg)
        try:
            rate = float(m.group(2))
        except ValueError:
            rate = None
        if rate is not None and rate <= 0:
            rate = None
        brand = link.group(2) if link else "?"
        hotels.append({
            "key": f"{brand}:{m.group(1)}",
            "brand": brand,
            "country": country,
            "name": unescape(re.sub(r"<.*?>", "", name.group(1))).strip() if name else m.group(1),
            "rate": rate,
            "points": int(m.group(3)),
            "cur": cur.group(1) if cur else "",
            "url": BASE + urllib.parse.quote(unescape(link.group(1)), safe="/?=&") if link else "",
        })
    return hotels


def check(h, past):
    """只跟這間飯店自己的歷史比,不跟其他飯店比。"""
    reasons = []
    pts = [p for _, p in past if p > 0]
    rates = [r for r, _ in past if r]

    # 點數
    if h["points"] > 0 and pts:
        last = pts[-1]
        if h["points"] <= last * LAST_DROP:
            reasons.append(f"點數 {last} → {h['points']}(比上次低 {100 - h['points'] / last * 100:.0f}%)")
        elif len(pts) >= MIN_SAMPLES:
            med = statistics.median(pts)
            if h["points"] <= med * POINTS_DROP:
                reasons.append(f"點數 {h['points']}(該飯店歷史中位數 {med:.0f},低 {100 - h['points'] / med * 100:.0f}%)")

    # 現金房價
    if h["rate"] and rates:
        last = rates[-1]
        if h["rate"] <= last * RATE_LAST_DROP:
            reasons.append(f"房價 {last:.0f} → {h['rate']:.0f}(比上次低 {100 - h['rate'] / last * 100:.0f}%)")
        elif len(rates) >= MIN_SAMPLES:
            med = statistics.median(rates)
            if h["rate"] <= med * RATE_DROP:
                reasons.append(f"房價 {h['rate']:.0f}(該飯店歷史中位數 {med:.0f},低 {100 - h['rate'] / med * 100:.0f}%)")

    return reasons


def send(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print(text)
        return
    for i in range(0, len(text), 3900):
        data = urllib.parse.urlencode({
            "chat_id": chat,
            "text": text[i:i + 3900],
            "disable_web_page_preview": "true",
        }).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=30)


def main():
    hist = {}
    if os.path.exists(HISTORY):
        with open(HISTORY, encoding="utf-8") as f:
            hist = json.load(f)
    first_run = not hist
    now = int(time.time())
    alerts, total, brands = [], 0, {}

    for idx, country in enumerate(COUNTRIES):
        if idx > 0:
            time.sleep(SLEEP_BETWEEN)
        try:
            hotels = parse(fetch(country), country)
        except Exception as e:
            print(f"[{country}] 抓取失敗: {e}")
            continue
        total += len(hotels)
        for h in hotels:
            brands[h["brand"]] = brands.get(h["brand"], 0) + 1
        print(f"[{country}] {len(hotels)} 間")

        for h in hotels:
            rec = hist.setdefault(h["key"], {"name": h["name"], "samples": [], "alerted": ""})
            past = [(s[1], s[2]) for s in rec["samples"]]
            reasons = check(h, past)
            sig = f"{h['rate']}|{h['points']}"
            if reasons and rec.get("alerted") != sig:
                rec["alerted"] = sig
                alerts.append(
                    f"🚨 {h['name']}({h['brand']}/{country})\n"
                    f"現價 {h['rate']} {h['cur']} / {h['points']} 點\n"
                    + "\n".join("・" + r for r in reasons)
                    + f"\n{h['url']}"
                )
            elif not reasons:
                rec["alerted"] = ""
            if not rec["samples"] or (rec["samples"][-1][1], rec["samples"][-1][2]) != (h["rate"], h["points"]):
                rec["samples"].append([now, h["rate"], h["points"]])
                rec["samples"] = rec["samples"][-MAX_SAMPLES:]

    print("品牌統計:", brands)
    if total == 0:
        raise SystemExit("沒有抓到任何飯店,請檢查網站是否改版或擋住 GitHub")

    with open(HISTORY, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, separators=(",", ":"), sort_keys=True)

    if first_run:
        send(f"✅ 首次掃描完成,共 {total} 間飯店,開始累積歷史資料。品牌統計:{brands}")
    if alerts:
        send("\n\n".join(alerts))


main()
