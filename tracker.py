#!/usr/bin/env python3
"""Трекер вигідних лотів eBay.

Шукає активні лоти (б/у, аукціони, "Купити зараз") за ключовими словами з config.yaml,
порівнює ціну з медіаною проданих лотів eBay, цінами Amazon (Keepa) і ручною ціною,
шле знахідки в Telegram і будує дашборд docs/index.html.

Запуск:  python tracker.py            # бойовий режим (потрібні ключі в змінних середовища)
         python tracker.py --demo     # тест на вигаданих даних, без мережі
"""
from __future__ import annotations

import argparse
import base64
import csv
import html
import json
import os
import re
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "data" / "state.json"
DEALS_FILE = ROOT / "data" / "deals.json"
ADHOC_FILE = ROOT / "data" / "adhoc.json"
ADHOC_MD = ROOT / "data" / "adhoc.md"
CSV_FILE = ROOT / "docs" / "deals.csv"
HTML_FILE = ROOT / "docs" / "index.html"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
NOW = datetime.now(timezone.utc)


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- eBay Browse API
class EbayAPI:
    TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
    SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"

    def __init__(self, client_id: str, client_secret: str):
        self.client_id, self.client_secret = client_id, client_secret
        self.token = None

    def _auth(self) -> str:
        if self.token:
            return self.token
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        r = requests.post(self.TOKEN_URL, timeout=30, headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded"},
            data={"grant_type": "client_credentials",
                  "scope": "https://api.ebay.com/oauth/api_scope"})
        r.raise_for_status()
        self.token = r.json()["access_token"]
        return self.token

    def search(self, s: dict) -> list[dict]:
        filters = [
            "conditions:{" + "|".join(s["conditions"]) + "}",
            "buyingOptions:{" + "|".join(s["buying_options"]) + "}",
            "itemLocationCountry:US",
            "priceCurrency:USD",
        ]
        if s.get("max_price_usd"):
            filters.append(f"price:[..{s['max_price_usd']}]")
        out, offset = [], 0
        while len(out) < s["max_results"]:
            limit = min(50, s["max_results"] - len(out))
            r = requests.get(self.SEARCH_URL, timeout=30, params={
                "q": s["query"], "filter": ",".join(filters),
                "sort": s.get("sort", "newlyListed"), "limit": limit, "offset": offset},
                headers={"Authorization": f"Bearer {self._auth()}",
                         "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"})
            r.raise_for_status()
            items = r.json().get("itemSummaries", [])
            out += [normalize_item(i) for i in items]
            if len(items) < limit:
                break
            offset += limit
        return out

    def market_prices(self, s: dict) -> list[float]:
        """Ціни (з доставкою) активних лотів "Купити зараз" — ринкова ціна, за яку зараз продають."""
        filters = ["conditions:{" + "|".join(s["conditions"]) + "}",
                   "buyingOptions:{FIXED_PRICE}", "itemLocationCountry:US", "priceCurrency:USD"]
        r = requests.get(self.SEARCH_URL, timeout=30, params={
            "q": s["query"], "filter": ",".join(filters), "limit": 100},
            headers={"Authorization": f"Bearer {self._auth()}",
                     "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"})
        r.raise_for_status()
        out = []
        for i in r.json().get("itemSummaries", []):
            it = normalize_item(i)
            if it["price"] and title_ok(it["title"], s):
                out.append(it["price"] + it["shipping"])
        return out


def _money(obj) -> float | None:
    try:
        return float(obj["value"])
    except Exception:
        return None


def normalize_item(i: dict) -> dict:
    opts = i.get("buyingOptions", [])
    is_auction = "AUCTION" in opts and "FIXED_PRICE" not in opts
    price = _money(i.get("currentBidPrice")) if is_auction else None
    price = price if price is not None else _money(i.get("price"))
    ship = None
    for so in i.get("shippingOptions", []) or []:
        c = _money(so.get("shippingCost"))
        if c is not None:
            ship = c if ship is None else min(ship, c)
    return {
        "id": i.get("itemId"),
        "title": i.get("title", ""),
        "price": price,
        "shipping": ship if ship is not None else 0.0,
        "shipping_known": ship is not None,
        "condition": i.get("condition", ""),
        "url": i.get("itemWebUrl", ""),
        "image": (i.get("image") or {}).get("imageUrl", ""),
        "auction": is_auction,
        "bids": i.get("bidCount", 0),
        "ends": i.get("itemEndDate"),
    }


# ---------------------------------------------------------------- ринкові ціни
def ebay_sold_prices(query: str, conditions: list[str]) -> list[float]:
    """Ціни проданих лотів з публічної сторінки eBay (останні ~90 днів)."""
    params = {"_nkw": query, "LH_Sold": "1", "LH_Complete": "1", "_ipg": "120",
              "LH_PrefLoc": "1"}
    if conditions == ["USED"]:
        params["LH_ItemCondition"] = "3000"
    elif conditions == ["NEW"]:
        params["LH_ItemCondition"] = "1000"
    r = requests.get("https://www.ebay.com/sch/i.html", params=params, timeout=30,
                     headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    r.raise_for_status()
    return parse_sold_html(r.text)


PRICE_RE = re.compile(r"\$([\d,]+\.\d{2})")


def parse_sold_html(page: str) -> list[float]:
    # eBay має дві верстки: старі "s-item" і нові "s-card". Ріжемо на картки й беремо першу ціну.
    chunks = re.split(r'<li[^>]+class="[^"]*\bs-(?:item|card)\b', page)[1:]
    prices = []
    for ch in chunks:
        if "Shop on eBay" in ch[:2000]:      # рекламна заглушка
            continue
        m = re.search(r'class="[^"]*s-(?:item|card)__price[^"]*"[^>]*>(.*?)</', ch, re.S)
        text = m.group(1) if m else ch[:3000]
        if " to " in text:                    # діапазон цін (варіації) — пропускаємо
            continue
        pm = PRICE_RE.search(text)
        if pm:
            prices.append(float(pm.group(1).replace(",", "")))
    return prices


def robust_median(vals: list[float]) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    if len(vals) >= 8:                        # відкидаємо по 10% з країв
        k = len(vals) // 10
        vals = vals[k:len(vals) - k]
    return round(statistics.median(vals), 2)


def keepa_amazon_price(query: str, key: str) -> float | None:
    r = requests.get("https://api.keepa.com/search", timeout=40, params={
        "key": key, "domain": 1, "type": "product", "term": query, "stats": 30, "page": 0})
    r.raise_for_status()
    best = []
    for p in (r.json().get("products") or [])[:3]:
        cur = (p.get("stats") or {}).get("current") or []
        cands = [cur[i] for i in (0, 1) if len(cur) > i and cur[i] and cur[i] > 0]
        if cands:
            best.append(min(cands) / 100)
    return round(min(best), 2) if best else None


# ---------------------------------------------------------------- логіка
def merged(defaults: dict, s: dict) -> dict:
    m = {**defaults, **s}
    m["exclude"] = [w.lower() for w in m.get("exclude", [])]
    m["must"] = [w.lower() for w in re.findall(r"\w+", m["query"])] if m.get("require_all_words", True) else []
    return m


def title_ok(title: str, s: dict) -> bool:
    t = title.lower()
    return all(w in t for w in s["must"]) and not any(w in t for w in s["exclude"])


def evaluate(item: dict, s: dict, refs: dict) -> dict | None:
    if item["price"] is None:
        return None
    if not title_ok(item["title"], s):
        return None
    if s.get("max_price_usd") and item["price"] > s["max_price_usd"]:
        return None
    if item["auction"]:
        try:
            ends = datetime.fromisoformat(item["ends"].replace("Z", "+00:00"))
        except Exception:
            return None
        hours_left = (ends - NOW).total_seconds() / 3600
        if not 0 < hours_left <= s["auction_ending_hours"]:
            return None
        item["hours_left"] = round(hours_left, 1)

    usable = {k: v for k, v in refs.items() if v and k in s["compare_with"]}
    if not usable:
        return None
    vals = list(usable.values())
    ref = {"min": min, "max": max}.get(s["reference_mode"], statistics.median)(vals)

    cost = item["price"] + item["shipping"]
    discount = (1 - cost / ref) * 100
    profit = ref * (1 - s["resale_fee_pct"] / 100) - s["resale_shipping_usd"] - cost
    if discount < s["min_discount_pct"] or profit < s["min_profit_usd"]:
        return None
    # максимальна ставка, за якої ще лишається min_profit_usd прибутку
    max_bid = ref * (1 - s["resale_fee_pct"] / 100) - s["resale_shipping_usd"] - item["shipping"] - s["min_profit_usd"]
    return {**item, "query": s["query"], "cost": round(cost, 2), "ref": round(ref, 2),
            "max_bid": round(max_bid, 2),
            "refs": usable, "discount": round(discount, 1), "profit": round(profit, 2),
            "found": NOW.isoformat(timespec="minutes")}


# ---------------------------------------------------------------- Telegram
def tg_send(deal: dict, token: str, chat: str) -> None:
    e = html.escape
    kind = (f"🔨 Аукціон, ставок: {deal['bids']}, лишилось {deal.get('hours_left', '?')} год"
            if deal["auction"] else "🛒 Купити зараз")
    names = {"ebay_model": "ця модель на eBay", "ebay_active": "eBay зараз", "ebay_sold": "eBay продані", "amazon": "Amazon", "manual": "ручна"}
    refs = ", ".join(f"{names[k]} ${v:g}" for k, v in deal["refs"].items())
    ship = f"${deal['shipping']:g}" if deal["shipping_known"] else "? (уточни)"
    cap = (f"<b>💰 −{deal['discount']:.0f}% | прибуток ~${deal['profit']:.0f}</b>\n"
           f"{e(deal['title'][:180])}\n\n"
           f"Ціна: <b>${deal['price']:g}</b> + доставка {ship} = ${deal['cost']:g}\n"
           f"Ринок: ${deal['ref']:g} ({e(refs)})\n"
           + (f"Макс. ставка: <b>${deal['max_bid']:.0f}</b>\n" if deal["auction"] else "") +
           f"{kind}\nСтан: {e(deal['condition'])}\nЗапит: {e(deal['query'])}\n"
           f"<a href=\"{e(deal['url'])}\">Відкрити на eBay</a>")
    base = f"https://api.telegram.org/bot{token}"
    try:
        if deal["image"]:
            r = requests.post(f"{base}/sendPhoto", timeout=30, data={
                "chat_id": chat, "photo": deal["image"], "caption": cap[:1024],
                "parse_mode": "HTML"})
            if r.ok:
                return
        requests.post(f"{base}/sendMessage", timeout=30, data={
            "chat_id": chat, "text": cap, "parse_mode": "HTML",
            "disable_web_page_preview": "false"}).raise_for_status()
    except Exception as ex:
        log(f"  Telegram помилка: {ex}")


# ---------------------------------------------------------------- дашборд
def write_outputs(deals: list[dict]) -> None:
    CSV_FILE.parent.mkdir(parents=True, exist_ok=True)
    cols = ["found", "discount", "profit", "cost", "max_bid", "ref", "price", "shipping", "auction",
            "hours_left", "bids", "condition", "query", "title", "url"]
    with CSV_FILE.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(deals)
    data = json.dumps(deals, ensure_ascii=False).replace("</", "<\\/")
    adhoc = json.dumps(load_json(ADHOC_FILE, {}), ensure_ascii=False).replace("</", "<\\/")
    tpl = (ROOT / "dashboard_template.html").read_text(encoding="utf-8")
    HTML_FILE.write_text(tpl.replace("__DATA__", data).replace("__ADHOC__", adhoc)
                         .replace("__UPDATED__", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")),
                         encoding="utf-8")


# ---------------------------------------------------------------- головний цикл
def run(demo: bool) -> None:
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    defaults = cfg.get("defaults", {})
    state = load_json(STATE_FILE, {"seen": {}, "comps": {}})
    all_deals = load_json(DEALS_FILE, [])

    tg_token, tg_chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    keepa_key = os.getenv("KEEPA_API_KEY")
    if demo:
        import demo_data
        api = demo_data.FakeAPI()
        tg_token = tg_chat = None
    else:
        cid, sec = os.getenv("EBAY_CLIENT_ID"), os.getenv("EBAY_CLIENT_SECRET")
        if not cid or not sec:
            sys.exit("Немає EBAY_CLIENT_ID / EBAY_CLIENT_SECRET — див. README.")
        api = EbayAPI(cid, sec)

    new_deals = []
    for raw in cfg.get("searches", []):
        s = merged(defaults, raw)
        log(f"Пошук: {s['query']}")
        # --- ринкові ціни: кожне джерело кешується на 24 год, невдалі спроби повторюються
        ck = s["query"].lower() + "|" + ",".join(s["conditions"])
        comp = state["comps"].setdefault(ck, {})

        def stale(src):
            ts = comp.get(src + "_ts")
            return comp.get(src) is None or not ts or NOW - datetime.fromisoformat(ts) > timedelta(hours=24)

        def put(src, val, n=None):
            if val is not None:
                comp[src], comp[src + "_ts"] = val, NOW.isoformat()
            if n is not None:
                comp[src + "_n"] = n

        if "ebay_active" in s["compare_with"] and stale("ebay_active"):
            try:
                act = demo_data.sold(s["query"]) if demo else api.market_prices(s)
                put("ebay_active", robust_median(act) if len(act) >= s["min_market_samples"] else None, len(act))
            except Exception as ex:
                log(f"  ціни активних лотів недоступні: {ex}")
        if "ebay_sold" in s["compare_with"] and stale("ebay_sold"):
            try:
                sold = demo_data.sold(s["query"]) if demo else ebay_sold_prices(s["query"], s["conditions"])
                put("ebay_sold", robust_median(sold) if len(sold) >= s["min_sold_samples"] else None, len(sold))
            except Exception as ex:
                log(f"  продані eBay недоступні: {ex}")
        if "amazon" in s["compare_with"] and (keepa_key or demo) and stale("amazon"):
            try:
                put("amazon", demo_data.amazon(s["query"]) if demo else keepa_amazon_price(s["query"], keepa_key))
            except Exception as ex:
                log(f"  Keepa недоступний: {ex}")
        refs = {"ebay_active": comp.get("ebay_active"), "ebay_sold": comp.get("ebay_sold"),
                "amazon": comp.get("amazon"), "manual": s.get("manual_price_usd")}
        log(f"  ринок: eBay активні={refs['ebay_active']} (n={comp.get('ebay_active_n', 0)}), "
            f"eBay продані={refs['ebay_sold']}, Amazon={refs['amazon']}, ручна={refs['manual']}")

        try:
            items = api.search(s)
        except Exception as ex:
            log(f"  помилка пошуку eBay: {ex}")
            continue
        found = 0
        for it in items:
            d = evaluate(it, s, refs)
            if not d:
                continue
            prev = state["seen"].get(d["id"])
            # повторне сповіщення лише якщо ціна впала ще на 10%+
            if prev and d["cost"] > prev * 0.9:
                continue
            state["seen"][d["id"]] = d["cost"]
            new_deals.append(d)
            found += 1
            if tg_token and tg_chat:
                tg_send(d, tg_token, tg_chat)
                time.sleep(1)
        log(f"  активних лотів: {len(items)}, нових вигідних: {found}")

    # --- дашборд: нові + старі, що ще не закінчились (і не старші 7 днів)
    by_id = {d["id"]: d for d in all_deals}
    by_id.update({d["id"]: d for d in new_deals})
    keep = []
    for d in by_id.values():
        try:
            ended = d.get("ends") and datetime.fromisoformat(d["ends"].replace("Z", "+00:00")) < NOW
            old = NOW - datetime.fromisoformat(d["found"]) > timedelta(days=7)
        except Exception:
            ended = old = False
        if not ended and not old:
            keep.append(d)
    keep.sort(key=lambda d: d["profit"], reverse=True)
    # чистимо state від записів старших за 30 днів не робимо — id унікальні; обмежимо розмір
    if len(state["seen"]) > 20000:
        state["seen"] = dict(list(state["seen"].items())[-10000:])
    save_json(STATE_FILE, state)
    save_json(DEALS_FILE, keep)
    write_outputs(keep)
    log(f"Готово. Нових знахідок: {len(new_deals)}, у дашборді: {len(keep)}")


# ---------------------------------------------------------------- разовий пошук (з дашборду)
MODEL_RE = re.compile(r"\b(?=[A-Za-z0-9-]*\d)[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+\b|\b(?=[A-Za-z]*\d)(?=\d*[A-Za-z])[A-Za-z0-9]{4,}\b")
YEAR_RE = re.compile(r"^(19|20)\d\d(-(19|20)?\d\d)?$")


def extract_model(title: str) -> str | None:
    """Номер моделі з назви: 2767-20, 48-11-1850, DCD791D2 ... (роки й розміри відкидаються)."""
    for m in MODEL_RE.findall(title):
        t = m.strip("-")
        if YEAR_RE.match(t) or re.fullmatch(r"\d+(mm|cm|in|ah|v|w|pcs|pc|ft|lb|lbs|oz)", t, re.I):
            continue
        if re.fullmatch(r"\d{1,3}(-\d{1,3})?", t):       # 18-20, 1-2 ...
            continue
        return t.upper()
    return None


def run_adhoc(query: str, hours: float, demo: bool, auctions_only: bool = False) -> None:
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    d0 = cfg.get("defaults", {})
    s = merged(d0, {"query": query, "conditions": ["USED", "NEW"],
                    "buying_options": ["AUCTION", "FIXED_PRICE"], "auction_ending_hours": hours,
                    "max_results": 200, "compare_with": ["ebay_model"], "reference_mode": "min"})
    if demo:
        import demo_data
        api = demo_data.FakeAPI()
    else:
        api = EbayAPI(os.environ["EBAY_CLIENT_ID"], os.environ["EBAY_CLIENT_SECRET"])
    log(f"Разовий пошук: {query} (аукціони до {hours} год)")
    # аукціони — ті, що закінчуються найближче; "Купити зараз" — найновіші
    items = api.search({**s, "buying_options": ["AUCTION"], "sort": "endingSoonest", "max_results": 200})
    seen_ids = {i["id"] for i in items}
    if not auctions_only:
        items += [i for i in api.search({**s, "buying_options": ["FIXED_PRICE"], "max_results": 100})
                  if i["id"] not in seen_ids]
    log(f"  активних лотів: {len(items)}")
    cache, deals, calls = {}, [], 0
    for it in items:
        if not title_ok(it["title"], s):
            continue
        model = extract_model(it["title"])
        if not model:
            continue
        bucket = "NEW" if "new" in (it["condition"] or "").lower() and "open box" not in it["condition"].lower() else "USED"
        key = (model, bucket)
        if key not in cache:
            if calls >= 80:                    # бережемо ліміт eBay API
                continue
            calls += 1
            ms = merged(d0, {"query": f"{query} {model}", "conditions": [bucket]})
            try:
                prices = demo_data.sold(ms["query"]) if demo else api.market_prices(ms)
            except Exception as ex:
                log(f"  {model}: {ex}")
                prices = []
            cache[key] = robust_median(prices) if len(prices) >= 5 else None
        ref = cache[key]
        d = evaluate(it, s, {"ebay_model": ref})
        if d:
            d["model"] = model
            deals.append(d)
    deals.sort(key=lambda d: d["profit"], reverse=True)
    save_json(ADHOC_FILE, {"query": query, "hours": hours, "auctions_only": auctions_only, "ts": NOW.isoformat(timespec="minutes"),
                           "checked": len(items), "models": len(cache), "deals": deals})
    # коротке зведення для коментаря на GitHub
    lines = [f"### Разовий пошук: {query}",
             f"{'Тільки аукціони, ' if auctions_only else ''}до кінця ≤ {hours:g} год. Перевірено {len(items)} лотів, моделей порівняно: {len(cache)}, вигідних: **{len(deals)}**",
             f"Дашборд: https://7etruk.github.io/deal-tracker/?tab=adhoc", ""]
    if deals:
        lines += ["| Прибуток | Знижка | Ціна | Макс. ставка | Ринок моделі | Тип | Лот |", "|---|---|---|---|---|---|---|"]
        for d in deals[:25]:
            kind = f"Аукціон, {d.get('hours_left', '?')} год, {d['bids']} ст." if d["auction"] else "Купити зараз"
            t = d["title"].replace("|", "/")[:80]
            lines.append(f"| ${d['profit']:.0f} | −{d['discount']:.0f}% | ${d['cost']:g} | {('$%.0f' % d['max_bid']) if d['auction'] else '—'} | ${d['ref']:g} ({d['model']}) | {kind} | [{t}]({d['url']}) |")
    ADHOC_MD.write_text("\n".join(lines), encoding="utf-8")
    write_outputs(load_json(DEALS_FILE, []))
    log(f"Готово. Вигідних: {len(deals)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="тест на вигаданих даних")
    ap.add_argument("--query", help="разовий пошук за ключовим словом")
    ap.add_argument("--hours", type=float, default=24, help="аукціони, що закінчуються протягом N год")
    ap.add_argument("--auctions-only", action="store_true", help="лише аукціони")
    a = ap.parse_args()
    if a.query:
        run_adhoc(a.query.strip(), a.hours, a.demo, a.auctions_only)
    else:
        run(a.demo)
