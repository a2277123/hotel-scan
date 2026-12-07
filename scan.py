import json, os, re, statistics, time, urllib.parse, urllib.request
from html import unescape

# ===== 設定區 =====
COUNTRIES = [
    "China", "Thailand", "Vietnam", "Japan", "South Korea",
    "Malaysia", "Indonesia", "Hong Kong", "Macau", "Taiwan",
]
POINTS_DROP = 0.6   # 點數 <= 歷史中位數 x 0.6 就警報
RATE_DROP = 0.5     # 房價 <= 歷史中位數 x 0.5 就警報
VALUE_MULT = 2.0    # 房價/點數比 >= 該國中位數 x 2 就警報
LAST_DROP = 0.6     # 點數 <= 上一次紀錄 x 0.6 就警報
MIN_SAMPLES = 2     # 歷史至少幾筆,歷史中位數的兩條規則才啟用
MAX_SAMPLES = 100
SLEEP_BETWEEN = 3   # 每抓完一個國家休息幾秒,避免請求太密集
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


def check(h, past, med_ratio):
    reasons = []
    pts = [p for _, p in past if p > 0]
    if h["points"] > 0 and len(pts) >= MIN_SAMPLES:
        med = statistics.median(pts)
        if h["points"] <= med * POINTS_DROP:
            reasons.append(f"點數 {h['points']}(歷史中位數 {med:.0f},低 {100 - h['points'] / med * 100:.0f}%)")
    if h["points"] > 0 and pts and h["points"] <= pts[-1] * LAST_DROP:
        reasons.append(f"點數從上次的 {pts[-1]} 掉到 {h['points']}")
    rates = [r for r, _ in past if r]
    if h["rate"] and len(rates) >= MIN_SAMPLES:
        med = statistics.median(rates)
        if h["rate"] <= med * RATE_DROP:
            reasons.append(f"房價 {h['rate']:.0f}(歷史中位數 {med:.0f},低 {100 - h['rate'] / med * 100:.0f}%)")
    if med_ratio and h["rate"] and h["points"] > 0:
        ratio = h["rate"] / h["points"]
        if ratio >= med_ratio * VALUE_MULT:
            reasons.append(f"房價/點數比 {ratio:.3f},是該國中位數的 {ratio / med_ratio:.1f} 倍")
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
        ratios = [h["rate"] / h["points"] for h in hotels if h["rate"] and h["points"] > 0]
        med_ratio = statistics.median(ratios) if len(ratios) >= 10 else None
        print(f"[{country}] {len(hotels)} 間")

        for h in hotels:
            rec = hist.setdefault(h["key"], {"name": h["name"], "samples": [], "alerted": ""})
            past = [(s[1], s[2]) for s in rec["samples"]]
            reasons = check(h, past, med_ratio)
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
