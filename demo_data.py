"""Вигадані дані для перевірки трекера без мережі (python tracker.py --demo)."""
import random
from datetime import datetime, timedelta, timezone

random.seed(7)
_now = datetime.now(timezone.utc)


def sold(query):
    base = 110 if "W10503278" in query else 140 if "W10219463" in query else 95
    return [round(base * random.uniform(0.8, 1.2), 2) for _ in range(25)]


def amazon(query):
    return 160.0 if "W10219463" in query else None


class FakeAPI:
    def search(self, s):
        out = []
        for n in range(12):
            auction = n % 3 == 0
            price = round(random.uniform(25, 140), 2)
            out.append({
                "id": f"v1|{abs(hash(s['query'])) % 10**6}{n}|0",
                "title": f"{s['query']} OEM tested #{n}" + (" for parts" if n == 5 else ""),
                "price": price, "shipping": 0.0 if n % 2 else 9.99, "shipping_known": n != 7,
                "condition": "Used", "url": "https://www.ebay.com/itm/000000",
                "image": "", "auction": auction, "bids": random.randint(0, 6) if auction else 0,
                "ends": (_now + timedelta(hours=random.uniform(1, 30))).isoformat().replace("+00:00", "Z"),
            })
        return out
