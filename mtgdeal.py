#!/usr/bin/env python3
"""
mtgdeal — หาการ์ด MTG จากร้านในไทย (Sabai Cards, Fizzy, 1st Pick)
แล้วคำนวณว่าซื้อจากร้านไหนบ้างถึงจะได้ราคารวม (รวมค่าส่ง) ต่ำสุด

ใช้งาน:
    python3 mtgdeal.py deck.txt
    python3 mtgdeal.py deck.txt --shipping 50 --min-condition LP --no-foil
    cat deck.txt | python3 mtgdeal.py -

ไม่ต้องลง library เพิ่ม (ใช้แค่ stdlib)
"""
from __future__ import annotations

import argparse
import csv
import hashlib
from http.cookiejar import CookieJar
import itertools
import json
import os
import re
import sys
import time
import unicodedata
from html import unescape as unescape_html
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, asdict

API_VERSION = "4"  # bump when the webapp API changes; the page shows a refresh banner on mismatch
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"
CACHE_DIR = os.environ.get("MTGDEAL_CACHE") or (
    "/tmp/mtgdeal-cache" if os.environ.get("VERCEL") else os.path.expanduser("~/.cache/mtgdeal"))

# condition rank: 0 = best
COND_RANK = {"NM": 0, "LP": 1, "MP": 2, "HP": 3, "DMG": 4}

BASIC_LANDS = {
    "plains", "island", "swamp", "mountain", "forest", "wastes",
    "snow covered plains", "snow covered island", "snow covered swamp",
    "snow covered mountain", "snow covered forest",
}

# listings whose name/set contains any of these are ignored by default
# (not tournament legal / not real cards / not English)
DEFAULT_EXCLUDE = [
    "art series", "art card", "oversized", "gold border", "world championship",
    "collectors' edition", "collector's edition", "international edition",
    "playtest", "jpn", "japanese", "token",
    # non-English printings (Yannick / Modcava / Nox put the language in the title)
    "french", "german", "italian", "spanish", "portuguese", "korean", "chinese", "russian",
    "(jp ", "(jp)", " jp alternate",
]


# ───────────────────────────── utils ─────────────────────────────

def norm(name: str) -> str:
    """normalize card name for matching: front face, no accents, lowercase, alnum only"""
    name = name.split("//")[0]
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    name = re.sub(r"[^a-z0-9]+", " ", name.lower())
    return name.strip()


def base_listing_name(name: str) -> str:
    """'Sol Ring - Human (0410)' / 'Lightning Bolt (Borderless)' -> card name"""
    name = re.sub(r"\s*[\(\[].*$", "", name)
    name = re.sub(r"\s+-\s+.*$", "", name)
    return name.strip()


def says_foil(text: str) -> bool:
    """'Surge Foil' -> True ; 'Standard Showdown Non-Foil' -> False"""
    return "foil" in re.sub(r"non[\s-]?foil", "", text.lower())


def http(url: str, method="GET", data=None, headers=None, timeout=30, retries=3):
    hdr = {"User-Agent": UA, "Accept": "application/json"}
    hdr.update(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        hdr["Content-Type"] = "application/json; charset=utf-8"
    last = None
    for attempt in range(retries):
        final = attempt == retries - 1
        try:
            req = urllib.request.Request(url, data=body, headers=hdr, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 500, 502, 503, 504) and not final:
                try:  # be polite: honour Retry-After when the shop sends one
                    wait = min(10.0, float(e.headers.get("Retry-After") or 0))
                except ValueError:
                    wait = 0
                time.sleep(wait or 1.5 * (attempt + 1) ** 2)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            last = e
            if not final:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"request failed: {url}: {last}")


class Cache:
    def __init__(self, ttl_min: float, enabled=True):
        self.ttl = ttl_min * 60
        self.enabled = enabled and ttl_min > 0
        if self.enabled:
            try:
                os.makedirs(CACHE_DIR, exist_ok=True)
            except OSError:
                self.enabled = False

    def _path(self, key):
        return os.path.join(CACHE_DIR, hashlib.sha1(key.encode()).hexdigest() + ".json")

    def get(self, key):
        if not self.enabled:
            return None
        p = self._path(key)
        if os.path.exists(p) and time.time() - os.path.getmtime(p) < self.ttl:
            with open(p) as f:
                return json.load(f)
        return None

    def put(self, key, value):
        if self.enabled:
            try:
                with open(self._path(key), "w") as f:
                    json.dump(value, f)
            except OSError:
                pass


# ───────────────────────────── data model ─────────────────────────────

@dataclass
class Listing:
    store: str
    card: str          # requested card name (normalized key)
    title: str         # listing title as shown in store
    set_name: str
    condition: str     # NM/LP/MP/HP/DMG
    foil: bool
    price: float       # THB per copy
    qty: int
    url: str = ""
    image: str = ""
    cart_id: str = ""  # Shopify variant id → exact-printing cart permalink


@dataclass
class DeckEntry:
    name: str
    qty: int
    key: str = field(init=False)

    def __post_init__(self):
        self.key = norm(self.name)


# ───────────────────────────── decklist parser ─────────────────────────────

SECTION_RE = re.compile(r"^(deck|main ?deck|mainboard|sideboard|commander|companion|"
                        r"maybeboard|considering|tokens?|about|name .*)\s*:?\s*$", re.I)
LINE_RE = re.compile(r"^(?:SB:\s*)?(\d+)\s*x?\s+(.+)$", re.I)


def parse_decklist(text: str, include_maybe=False) -> list[DeckEntry]:
    cards: dict[str, DeckEntry] = {}
    section = "deck"
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "//")):
            continue
        m = SECTION_RE.match(line)
        if m:
            section = m.group(1).lower()
            continue
        if section in ("maybeboard", "considering", "tokens", "token") and not include_maybe:
            continue
        m = LINE_RE.match(line)
        qty, name = (int(m.group(1)), m.group(2)) if m else (1, line)
        # strip set code / collector number / foil markers / tags:
        #   "Lightning Bolt (2X2) 117 *F*"  "Sol Ring [C21]"  "Card #tag"
        name = re.sub(r"\s+\([A-Za-z0-9]{2,8}\)(\s+\S+)?.*$", "", name)
        name = re.sub(r"\s+\[[^\]]*\].*$", "", name)
        name = re.sub(r"\s+\*[A-Z]+\*.*$", "", name)
        name = re.sub(r"\s+#\S+.*$", "", name)
        name = name.split(" // ")[0].split(" / ")[0].strip()
        if not name:
            continue
        k = norm(name)
        if k in cards:
            cards[k].qty += qty
        else:
            cards[k] = DeckEntry(name, qty)
    return list(cards.values())


# ───────────────────────────── stores ─────────────────────────────

class Store:
    name = "?"
    shipping = 0.0
    raise_errors = False  # webapp: error ต้องไม่กลายเป็น "ไม่มีของ" แล้วโดน CDN cache

    def fetch(self, deck: list[DeckEntry]) -> list[Listing]:
        raise NotImplementedError


class Sabai(Store):
    """sabaicards.com — Laravel + Inertia: search page returns JSON with X-Inertia header"""
    name = "sabai"
    BASE = "https://sabaicards.com"

    def __init__(self, cache: Cache, workers=3):  # Sabai's search is heavy on their side: keep it low
        self.cache, self.workers = cache, workers

    _ver = ("", 0.0)  # (inertia version, fetched at) — shared by every instance in this process

    def version(self, refresh=False):
        v, t = Sabai._ver
        if refresh or not v or time.time() - t > 3600:
            req = urllib.request.Request(self.BASE + "/", headers={"User-Agent": UA})
            html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
            m = re.search(r'&quot;version&quot;:&quot;([^&]+)&quot;', html) or \
                re.search(r'"version":"([^"]+)"', html)
            Sabai._ver = (m.group(1) if m else "", time.time())
        return Sabai._ver[0]

    def _search(self, card: DeckEntry) -> list[Listing]:
        ck = f"sabai:{card.key}"
        rows = self.cache.get(ck)
        if rows is None:
            rows, page = [], 1
            while True:
                q = urllib.parse.urlencode({"search": card.name, "page": page})
                url = f"{self.BASE}/products/singles?{q}"
                # Inertia partial reload: ask only for the product list ("datas"), not the page's
                # expansion/type filter lists → responses 4–30× smaller, lighter on Sabai's server
                hdr = {"X-Inertia": "true", "X-Requested-With": "XMLHttpRequest",
                       "X-Inertia-Partial-Component": "Products", "X-Inertia-Partial-Data": "datas"}
                try:
                    d = http(url, headers={**hdr, "X-Inertia-Version": self.version()}, timeout=25, retries=2)
                except urllib.error.HTTPError as e:
                    if e.code != 409:  # 409 = site redeployed, Inertia asset version changed
                        raise
                    d = http(url, headers={**hdr, "X-Inertia-Version": self.version(refresh=True)},
                             timeout=25, retries=2)
                data = d["props"]["datas"]
                rows += data["data"]
                if not data.get("next_page_url") or page >= 10:
                    break
                page += 1
            self.cache.put(ck, rows)
        out = []
        for r in rows:
            if norm(r.get("original_name") or base_listing_name(r["name"])) != card.key:
                continue
            if not r.get("status") or int(r.get("quantity") or 0) <= 0:
                continue
            foil = r.get("variation") == "foil" or says_foil(r["name"])
            out.append(Listing(self.name, card.key, r["name"], r.get("expansion") or "",
                               "NM", foil, float(r["price"]), int(r["quantity"]),
                               f"{self.BASE}/products/view/{r['id']}",
                               r.get("ck_image_path") or (self.BASE + r["image_path"] if r.get("image_path") else "")))
        return out

    BULK_CAP = 10  # the import preview lists at most this many printings per card (the cheapest ones)

    def bulk(self, deck) -> list[tuple[list[Listing], bool]]:
        """Many cards in one request, via the shop's decklist-import preview (adds nothing to a cart).
        -> per card, in order: (cheapest listings, more). more=True: there may be further
        printings, so use _search() when the complete list matters."""
        jar = CookieJar()
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        with op.open(urllib.request.Request(self.BASE + "/import", headers={"User-Agent": UA}), timeout=25) as r:
            r.read()
        token = next((c.value for c in jar if c.name == "XSRF-TOKEN"), "")
        # The preview matches names literally and Sabai stores them without accents. Asking for a
        # huge quantity makes it list every printing (up to BULK_CAP) instead of just enough copies.
        names = [unicodedata.normalize("NFKD", c.name).encode("ascii", "ignore").decode() for c in deck]
        body = {"mode": "text", "game": "mtg", "csv": "", "text": "\n".join(f"999 {n}" for n in names)}
        req = urllib.request.Request(self.BASE + "/cart/import/preview", data=json.dumps(body).encode(), headers={
            "User-Agent": UA, "Accept": "application/json", "Content-Type": "application/json",
            "X-Requested-With": "XMLHttpRequest", "X-XSRF-TOKEN": urllib.parse.unquote(token)})
        with op.open(req, timeout=25) as r:
            d = json.loads(r.read().decode("utf-8"))
        rows: dict[str, list] = {}
        for r in d["found"] + d["partial"]:
            rows.setdefault(norm(r["typed_name"]), []).append(r)
        answered = set(rows) | {norm(r["name"]) for r in d["notFound"]}
        out = []
        for c in deck:
            rs = rows.get(c.key, [])
            ls = [Listing(self.name, c.key, r["name"], r.get("expansion") or "", "NM",
                          r.get("variation") == "foil" or says_foil(r["name"]),
                          float(r["price"]), int(r["available_qty"]),
                          f"{self.BASE}/products/view/{r['product_id']}",
                          self.BASE + r["image_path"] if r.get("image_path") else "")
                  for r in rs if int(r.get("available_qty") or 0) > 0]
            out.append((ls, len(rs) >= self.BULK_CAP or c.key not in answered))
        return out

    def fetch(self, deck):
        out, rest = [], deck
        if len(deck) > 1:
            try:
                res = self.bulk(deck)
                out = [l for ls, more in res if not more for l in ls]
                rest = [c for c, (_, more) in zip(deck, res) if more]
            except Exception as e:  # the per-card search below still works
                print(f"  ! sabai bulk: {e}", file=sys.stderr)
        with ThreadPoolExecutor(self.workers) as ex:
            return out + [l for ls in ex.map(self._safe, rest) for l in ls]

    def _safe(self, card):
        try:
            return self._search(card)
        except Exception as e:
            if self.raise_errors:
                raise
            print(f"  ! sabai: {card.name}: {e}", file=sys.stderr)
            return []


class Fizzy(Store):
    """fizzyhobbystore.com — public REST API"""
    name = "fizzy"
    API = "https://api.fizzyhobbystore.com/api/v1"
    SITE = "https://www.fizzyhobbystore.com"
    BRAND = "901"  # Magic: The Gathering
    BRAND_SLUG = "magic-the-gathering-9qg3lqd905"
    # (stock field suffix, our condition, price field for non-foil)
    CONDS = [("nm", "NM", "price"), ("ex", "LP", "price_ex"),
             ("vg", "MP", "price_vg"), ("g", "HP", "price_g")]

    def __init__(self, cache: Cache, workers=6):
        self.cache, self.workers = cache, workers

    def _search(self, card: DeckEntry) -> list[Listing]:
        ck = f"fizzy:{card.key}"
        rows = self.cache.get(ck)
        if rows is None:
            rows, page = [], 1
            while True:
                q = urllib.parse.urlencode({
                    "page": page, "limit": 100, "slug": self.BRAND, "paper": "all",
                    "name": card.name, "stock": "available", "sort": "price_asc"})
                d = http(f"{self.API}/cards?{q}")
                batch = d.get("data") or []
                rows += batch
                total = (d.get("pagination") or {}).get("total", 0)
                if len(rows) >= total or not batch or page >= 10:
                    break
                page += 1
            self.cache.put(ck, rows)
        out = []
        for r in rows:
            if norm(base_listing_name(r["name"])) != card.key:
                continue
            foil = r.get("paper") == "foil"
            url = f"{self.SITE}/card/detail/{self.BRAND_SLUG}/{r.get('slug', '')}?paper={r.get('paper', 'nonFoil')}"
            for suf, cond, pfield in self.CONDS:
                qty = int(r.get(f"condition_{'f' if foil else ''}{suf}") or 0)
                if qty <= 0:
                    continue
                # foil rows: API already puts foil price into "price"
                base = float(r.get("price") or 0)
                price = base if foil or suf == "nm" else (float(r.get(pfield) or 0) or base)
                if price <= 0:
                    continue
                out.append(Listing(self.name, card.key, r["name"], r.get("group_name") or "",
                                   cond, foil, price, qty, url,
                                   r.get("image_scryfall") or r.get("image_url") or ""))
        return out

    def fetch(self, deck):
        with ThreadPoolExecutor(self.workers) as ex:
            return [l for ls in ex.map(self._safe, deck) for l in ls]

    def _safe(self, card):
        try:
            return self._search(card)
        except Exception as e:
            if self.raise_errors:
                raise
            print(f"  ! fizzy: {card.name}: {e}", file=sys.stderr)
            return []


class FirstPick(Store):
    """1stpickhs-onlineshop.com — Shopify + BinderPOS bulk decklist endpoint"""
    name = "1stpick"
    SHOP = "1st-pick-hobby-store.myshopify.com"
    SITE = "https://1stpickhs-onlineshop.com"
    API = "https://api.binderpos.com/external/shopify/decklist"
    COND_MAP = {"near mint": "NM", "lightly played": "LP", "moderately played": "MP",
                "heavily played": "HP", "damaged": "DMG"}

    def __init__(self, cache: Cache, chunk=40):
        self.cache, self.chunk = cache, chunk

    def fetch(self, deck):
        out, todo = [], []
        results: dict[str, list] = {}
        for c in deck:
            hit = self.cache.get(f"1stpick:{c.key}")
            if hit is None:
                todo.append(c)
            else:
                results[c.key] = hit
        for i in range(0, len(todo), self.chunk):
            part = todo[i:i + self.chunk]
            body = [{"card": c.name, "quantity": c.qty} for c in part]
            try:
                resp = http(f"{self.API}?storeUrl={self.SHOP}&type=mtg", method="POST", data=body, timeout=60)
            except Exception as e:
                if self.raise_errors:
                    raise
                print(f"  ! 1stpick: batch failed: {e}", file=sys.stderr)
                continue
            by_name = {norm(e.get("searchName", "")): e.get("products") or [] for e in resp}
            for c in part:
                prods = by_name.get(c.key, [])
                results[c.key] = prods
                self.cache.put(f"1stpick:{c.key}", prods)
        for c in deck:
            for p in results.get(c.key, []):
                if norm(p.get("name") or base_listing_name(p.get("title", ""))) != c.key:
                    continue
                for v in p.get("variants") or []:
                    qty = int(v.get("quantity") or 0)
                    if qty <= 0:
                        continue
                    t = (v.get("title") or "").lower()
                    foil = says_foil(t)
                    cond = next((cv for ck, cv in self.COND_MAP.items() if ck in t), "NM")
                    out.append(Listing(self.name, c.key, p.get("title", ""), p.get("setName") or "",
                                       cond, foil, float(v.get("price") or 0), qty,
                                       f"{self.SITE}/products/{p.get('handle', '')}",
                                       p.get("img") or p.get("tcgImage") or "",
                                       str(v.get("shopifyId") or "")))
        return out


class PerCardStore(Store):
    """ร้านที่ต้องค้นทีละใบ: subclass เขียนแค่ _rows(card) (ดิบ, cache ได้) กับ _parse(card, rows)"""
    workers = 6

    def __init__(self, cache: Cache):
        self.cache = cache

    def _rows(self, card: DeckEntry) -> list:
        raise NotImplementedError

    def _parse(self, card: DeckEntry, rows: list) -> list[Listing]:
        raise NotImplementedError

    def _one(self, card: DeckEntry) -> list[Listing]:
        try:
            ck = f"{self.name}:{card.key}"
            rows = self.cache.get(ck)
            if rows is None:
                rows = self._rows(card)
                self.cache.put(ck, rows)
            return self._parse(card, rows)
        except Exception as e:
            if self.raise_errors:
                raise
            print(f"  ! {self.name}: {card.name}: {e}", file=sys.stderr)
            return []

    def fetch(self, deck):
        with ThreadPoolExecutor(self.workers) as ex:
            return [l for ls in ex.map(self._one, deck) for l in ls]


def _slug(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower()).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


class Nox(PerCardStore):
    """noxtcg.com (เชียงใหม่) — Next.js + JSON API /api/games/mtg/cards"""
    name = "nox"
    SITE = "https://noxtcg.com"
    COND = {"NM": "NM", "EX": "LP", "LP": "LP", "VG": "MP", "MP": "MP", "G": "HP", "HP": "HP", "PL": "HP", "DMG": "DMG"}

    def _rows(self, card):
        rows, page = [], 1
        while page <= 5:
            q = urllib.parse.urlencode({"q": card.name, "in_stock": "true", "page_size": 100, "page": page})
            d = http(f"{self.SITE}/api/games/mtg/cards?{q}")
            rows += d.get("results") or []
            if not d.get("next"):
                break
            page += 1
        return rows

    def _parse(self, card, rows):
        out = []
        for r in rows:
            if r.get("is_sealed") or norm(base_listing_name(r.get("name", ""))) != card.key:
                continue
            foil = bool(r.get("is_foil"))
            url = f"{self.SITE}/cards/mtg/{r['id']}-{_slug(r['name'])}" + ("?variant=foils" if foil else "")
            img = (r.get("image_url") or "").replace("_200w.jpg", "_in_1000x1000.jpg")
            for st in r.get("stock") or []:
                qty = int(st.get("quantity") or 0)
                if qty > 0 and st.get("price_thb"):
                    out.append(Listing(self.name, card.key, r["name"], (r.get("set") or {}).get("name", ""),
                                       self.COND.get(str(st.get("condition")).upper(), "MP"), foil,
                                       float(st["price_thb"]), qty, url, img))
        return out


class TomorrowLion(PerCardStore):
    """tomorrowlion.com (แจ้งวัฒนะ) — Next.js + JSON API /api/cards"""
    name = "tomorrowlion"
    SITE = "https://www.tomorrowlion.com"

    def _rows(self, card):
        rows, page = [], 1
        while page <= 5:
            d = http(f"{self.SITE}/api/cards?" + urllib.parse.urlencode({"q": card.name, "page": page}))
            items = d.get("items") or []
            rows += items
            if not items or len(rows) >= int(d.get("total") or 0):
                break
            page += 1
        return rows

    def _parse(self, card, rows):
        out = []
        for r in rows:
            l = r.get("listing") or {}
            if norm(base_listing_name(r.get("name", ""))) != card.key or int(l.get("stock") or 0) <= 0:
                continue
            cond = str(l.get("condition") or "NM").upper()
            out.append(Listing(self.name, card.key, r["name"], r.get("set_name") or "",
                               cond if cond in COND_RANK else "NM", bool(l.get("foil")),
                               float(l.get("price") or r.get("price") or 0), int(l["stock"]),
                               f"{self.SITE}/card/{r['id']}",
                               self.SITE + r["imgN"] if r.get("imgN") else ""))
        return [l for l in out if l.price > 0]


class Modcava(PerCardStore):
    """modcava.com (ขอนแก่น) — Next.js + JSON API /api/products"""
    name = "modcava"
    SITE = "https://modcava.com"
    LANG = {"JP": "Japanese", "JA": "Japanese", "FR": "French", "DE": "German", "IT": "Italian",
            "ES": "Spanish", "PT": "Portuguese", "KO": "Korean", "ZH": "Chinese", "CN": "Chinese", "RU": "Russian"}

    def _rows(self, card):
        q = urllib.parse.urlencode({"search": card.name, "pageSize": 100})
        return http(f"{self.SITE}/api/products?{q}").get("data") or []

    def _parse(self, card, rows):
        out = []
        for r in rows:
            if (r.get("category") or {}).get("slug") != "mtg-single":
                continue
            if norm(base_listing_name(r.get("name", ""))) != card.key or int(r.get("stock") or 0) <= 0:
                continue
            slug = r.get("slug") or ""
            foil = "-foil" in slug
            lang = str(r.get("language") or "EN").upper()
            title = r["name"] + (f" ({self.LANG.get(lang, lang)})" if lang != "EN" else "")
            cond = str(r.get("condition") or "NM").upper()
            out.append(Listing(self.name, card.key, title, r.get("setName") or "",
                               cond if cond in COND_RANK else "NM", foil, float(r.get("price") or 0),
                               int(r["stock"]), f"{self.SITE}/products/{slug}", r.get("imageUrl") or ""))
        return [l for l in out if l.price > 0]


class Yannick(PerCardStore):
    """shop.yannickthegathering.com (กรุงเทพ) — Shopify; หน้า search มี JSON stock ของแต่ละ variant ฝังอยู่"""
    name = "yannick"
    SITE = "https://shop.yannickthegathering.com"
    workers = 3   # Shopify ลิมิต rate ค่อนข้างเข้ม
    COND = [("near mint", "NM"), ("lightly played", "LP"), ("moderately played", "MP"),
            ("heavily played", "HP"), ("damaged", "DMG")]

    def _html(self, url):
        hdr = {"User-Agent": UA, "Accept": "text/html"}
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers=hdr)
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.read().decode("utf-8", "ignore")
            except urllib.error.HTTPError as e:
                if e.code != 429 or attempt == 2:
                    raise
                time.sleep(2 * (attempt + 1))
            except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
                if attempt == 2:
                    raise
                time.sleep(1.5 * (attempt + 1))

    def _rows(self, card):
        rows, page = [], 1
        while page <= 5:
            q = urllib.parse.urlencode({"q": f'title:"{card.name}"', "type": "product",
                                        "options[unavailable_products]": "hide", "options[prefix]": "none",
                                        "page": page})
            html = self._html(f"{self.SITE}/search?{q}")
            parts = html.split('<div class="collection-product-card"')[1:]
            for c in parts:
                t = re.search(r'collection-product-title">\s*<a href="([^"?]+)[^>]*>([^<]*)', c)
                v = re.search(r'collection-variants-data">\s*(\{.*?\})\s*</script>', c, re.S)
                img = re.search(r'<img src="([^"]+)"', c)
                if not t or not v:
                    continue
                try:
                    variants = json.loads(v.group(1))["variants"]
                except (ValueError, KeyError):
                    continue
                rows.append({"href": t.group(1), "title": unescape_html(t.group(2).strip()),
                             "img": img.group(1) if img else "", "variants": variants})
            if len(parts) < 24 or f"page={page + 1}" not in html:
                break
            page += 1
        return rows

    def _parse(self, card, rows):
        out = []
        for r in rows:
            if norm(base_listing_name(r["title"])) != card.key:
                continue
            codes = re.findall(r"\(([A-Z0-9]{2,6})\)", r["title"])
            set_code = codes[-1] if codes else ""
            img = r["img"]
            if img.startswith("//"):
                img = "https:" + img
            for v in r["variants"]:
                qty = int(v.get("inventory_quantity") or 0)
                if qty <= 0 or not v.get("available", True):
                    continue
                t = (v.get("title") or "").lower()
                if "sealed" in t:  # Secret Lair boxes etc. share card names
                    continue
                cond = next((c for k, c in self.COND if k in t), "NM")
                out.append(Listing(self.name, card.key, r["title"], set_code, cond, says_foil(t),
                                   float(v.get("price") or 0) / 100, qty, self.SITE + r["href"], img,
                                   str(v.get("id") or "")))
        return [l for l in out if l.price > 0]


class Power9(PerCardStore):
    """power9cardstore.com — custom site, JSON API /api/stock (ราคาแยกตามสภาพ NM/EX/VG/G)"""
    name = "power9"
    SITE = "https://power9cardstore.com"
    COND = {"NM": "NM", "EX": "LP", "VG": "MP", "G": "HP"}

    def _rows(self, card):
        rows, page = [], 1
        while page <= 5:
            q = urllib.parse.urlencode({"grouped": "true", "withPrices": "true", "limit": 100,
                                        "search": card.name, "gameId": "mtg", "page": page})
            d = http(f"{self.SITE}/api/stock?{q}")
            rows += d.get("items") or []
            if page >= int((d.get("pagination") or {}).get("totalPages") or 1):
                break
            page += 1
        return rows

    def _parse(self, card, rows):
        out = []
        for r in rows:
            if r.get("gameId", "mtg") != "mtg" or norm(r.get("cardName") or "") != card.key:
                continue
            per = {}
            for st in r.get("stockIds") or [{"condition": r.get("condition"), "availableQty": r.get("availableQty")}]:
                c = str(st.get("condition") or "NM").upper()
                per[c] = per.get(c, 0) + int(st.get("availableQty") or 0)
            title = r["cardName"] + (f" ({r['variation']})" if r.get("variation") else "")
            url = f"{self.SITE}/shop?" + urllib.parse.urlencode({"game": "mtg", "search": r["cardName"]})
            for c, qty in per.items():
                price = float((r.get("prices") or {}).get(c) or r.get("priceTHB") or 0)
                if qty > 0 and price > 0:
                    out.append(Listing(self.name, card.key, title, r.get("setName") or r.get("set") or "",
                                       self.COND.get(c, "MP"), bool(r.get("foil")), price, qty, url,
                                       r.get("image") or ""))
        return out


STORES = {"sabai": Sabai, "fizzy": Fizzy, "1stpick": FirstPick, "yannick": Yannick,
          "nox": Nox, "tomorrowlion": TomorrowLion, "modcava": Modcava, "power9": Power9}
STORE_LABEL = {"sabai": "Sabai Cards", "fizzy": "Fizzy Hobby Store", "1stpick": "1st Pick Hobby Store",
               "yannick": "Yannick The Gathering", "nox": "Nox TCG", "tomorrowlion": "Tomorrow Lion",
               "modcava": "Modcava", "power9": "Power9 Card Store"}


# ───────────────────────────── optimizer ─────────────────────────────

@dataclass
class Pick:
    listing: Listing
    qty: int


def fill(deck, listings_by_card, stores: set[str]):
    """greedy cheapest per card restricted to `stores` — optimal for a fixed store set"""
    picks, missing, cost = [], {}, 0.0
    for c in deck:
        need = c.qty
        for l in listings_by_card.get(c.key, []):
            if need <= 0:
                break
            if l.store not in stores:
                continue
            take = min(need, l.qty)
            picks.append(Pick(l, take))
            cost += take * l.price
            need -= take
        if need > 0:
            missing[c.name] = need
    return picks, missing, cost


def optimize(deck, listings, shipping: dict[str, float], max_stores=None):
    by_card: dict[str, list[Listing]] = {}
    for l in listings:
        by_card.setdefault(l.card, []).append(l)
    for v in by_card.values():
        v.sort(key=lambda l: (l.price, not l.foil, COND_RANK[l.condition]))  # same price: foil first

    names = sorted({l.store for l in listings}) or list(shipping)
    best = None
    for r in range(1, len(names) + 1):
        if max_stores and r > max_stores:
            break
        for subset in itertools.combinations(names, r):
            picks, missing, cost = fill(deck, by_card, set(subset))
            used = {p.listing.store for p in picks}
            total = cost + sum(shipping.get(s, 0) for s in used)
            foils = sum(p.qty for p in picks if p.listing.foil)
            score = (sum(missing.values()), round(total, 2), -foils)
            if best is None or score < best[0]:
                best = (score, picks, missing, cost, total, used)
    _, picks, missing, cost, total, used = best
    return dict(picks=picks, missing=missing, cards_cost=cost, total=total, stores=used)


def single_store_summary(deck, listings, shipping):
    by_card: dict[str, list[Listing]] = {}
    for l in listings:
        by_card.setdefault(l.card, []).append(l)
    for v in by_card.values():
        v.sort(key=lambda l: l.price)
    total_need = sum(c.qty for c in deck)
    rows = []
    for s in STORES:
        picks, missing, cost = fill(deck, by_card, {s})
        got = total_need - sum(missing.values())
        rows.append((s, got, total_need, cost + (shipping.get(s, 0) if picks else 0)))
    return rows


# ───────────────────────────── output ─────────────────────────────

def money(x):
    return f"{x:,.0f}฿"


def report(deck, result, shipping, single, out_dir=None, show_urls=False):
    picks = result["picks"]
    print()
    print("═" * 78)
    print(" แผนซื้อที่ถูกที่สุด")
    print("═" * 78)
    for s in STORES:
        sp = [p for p in picks if p.listing.store == s]
        if not sp:
            continue
        sub = sum(p.qty * p.listing.price for p in sp)
        print(f"\n▶ {STORE_LABEL[s]}  —  {sum(p.qty for p in sp)} ใบ, การ์ด {money(sub)} + ส่ง {money(shipping.get(s, 0))}")
        print("  " + "-" * 74)
        for p in sorted(sp, key=lambda p: p.listing.title):
            l = p.listing
            tag = f"{l.condition}{' ✦foil' if l.foil else ''}"
            print(f"  {p.qty:>2} × {l.title[:38]:<38} {l.set_name[:18]:<18} {tag:<9} {money(l.price):>8}")
            if show_urls:
                print(f"       {l.url}")

    print("\n" + "─" * 78)
    print(f" ค่าการ์ด {money(result['cards_cost'])}  +  ค่าส่ง "
          f"{money(sum(shipping.get(s, 0) for s in result['stores']))}  =  รวม {money(result['total'])}")
    if result["missing"]:
        print(f"\n ✗ หาไม่ได้/ของไม่พอ ({sum(result['missing'].values())} ใบ):")
        for n, q in result["missing"].items():
            print(f"     {q} {n}")
    print("\n เทียบกับซื้อร้านเดียว:")
    for s, got, need, tot in single:
        print(f"   {STORE_LABEL[s]:<22} ได้ {got:>3}/{need:<3} ใบ  {money(tot):>10}")
    print("═" * 78)

    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, "plan.csv"), "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["store", "qty", "title", "set", "condition", "foil", "unit_price", "subtotal", "url"])
            for p in picks:
                l = p.listing
                w.writerow([STORE_LABEL[l.store], p.qty, l.title, l.set_name, l.condition,
                            "Y" if l.foil else "", l.price, p.qty * l.price, l.url])
        for s in STORES:
            sp = [p for p in picks if p.listing.store == s]
            if not sp:
                continue
            agg: dict[str, int] = {}
            for p in sp:
                n = next(c.name for c in deck if c.key == p.listing.card)
                agg[n] = agg.get(n, 0) + p.qty
            with open(os.path.join(out_dir, f"{s}.txt"), "w", encoding="utf-8") as f:
                f.write("\n".join(f"{q} {n}" for n, q in agg.items()) + "\n")
        if result["missing"]:
            with open(os.path.join(out_dir, "missing.txt"), "w", encoding="utf-8") as f:
                f.write("\n".join(f"{q} {n}" for n, q in result["missing"].items()) + "\n")
        print(f" บันทึกไฟล์ไว้ที่ {os.path.abspath(out_dir)}/ (plan.csv + รายการแยกร้านสำหรับ import)")


# ───────────────────────────── main ─────────────────────────────

def parse_shipping(s: str, stores) -> dict[str, float]:
    """'50' -> all stores 50 ; 'sabai=40,fizzy=50,1stpick=0' -> per store"""
    if re.fullmatch(r"\d+(\.\d+)?", s.strip()):
        return {k: float(s) for k in stores}
    out = {k: 0.0 for k in stores}
    for part in s.split(","):
        k, v = part.split("=")
        out[k.strip().lower()] = float(v)
    return out


def search(deck_text: str, stores=None, shipping: dict | None = None,
           max_stores=None, min_condition="MP", no_foil=False, include_basics=False,
           include_maybe=False, exclude="", allow_all=False, cache_min=30.0, progress=None):
    """ทำทุกขั้นตอน: parse → ดึงราคาจากร้าน → กรอง → optimize. คืนค่า dict (JSON-able)
    progress(event: dict) ถูกเรียกระหว่างทำงาน (ใช้ใน webapp)"""
    progress = progress or (lambda e: None)
    deck = parse_decklist(deck_text, include_maybe)
    skipped = []
    if not include_basics:
        skipped = [c.name for c in deck if c.key in BASIC_LANDS]
        deck = [c for c in deck if c.key not in BASIC_LANDS]
    if not deck:
        raise ValueError("decklist ว่าง (หรือมีแต่ basic land)")
    stores = [s for s in (stores or STORES) if s in STORES]
    if not stores:
        raise ValueError("ต้องเลือกอย่างน้อย 1 ร้าน")
    shipping = {s: float((shipping or {}).get(s, 50)) for s in stores}
    cache = Cache(cache_min)
    progress({"type": "deck", "names": len(deck), "copies": sum(c.qty for c in deck), "skipped": skipped})

    listings: list[Listing] = []
    errors = []
    for s in stores:
        t = time.time()
        progress({"type": "store_start", "store": s, "label": STORE_LABEL[s]})
        try:
            got = STORES[s](cache).fetch(deck)
        except Exception as e:
            got = []
            errors.append(f"{STORE_LABEL[s]}: {e}")
        listings += got
        progress({"type": "store_done", "store": s, "count": len(got), "secs": round(time.time() - t, 1)})

    excl = [] if allow_all else list(DEFAULT_EXCLUDE)
    excl += [e.strip().lower() for e in exclude.split(",") if e.strip()]
    max_rank = COND_RANK[min_condition]
    listings = [l for l in listings
                if COND_RANK[l.condition] <= max_rank
                and not (no_foil and l.foil)
                and not any(e in f"{l.title} {l.set_name}".lower() for e in excl)]

    r = optimize(deck, listings, shipping, max_stores)
    names = {c.key: c.name for c in deck}
    single = single_store_summary(deck, listings, {s: shipping.get(s, 0) for s in STORES})
    return {
        "total": r["total"], "cards_cost": r["cards_cost"],
        "shipping": {s: shipping[s] for s in r["stores"]},
        "stores": [s for s in STORES if s in r["stores"]],
        "missing": r["missing"],
        "picks": [dict(asdict(p.listing), buy=p.qty, card_name=names[p.listing.card]) for p in r["picks"]],
        "single": [dict(store=s, got=g, need=n, total=t) for s, g, n, t in single if s in stores],
        "skipped": skipped, "errors": errors,
        "labels": STORE_LABEL,
    }


def fetch_card(store: str, name: str, fresh=False) -> dict:
    """API ของ webapp: ราคาการ์ดใบเดียวจากร้านเดียว
    แยกทีละใบเพื่อให้ CDN cache ได้ต่อใบ (คนอื่นค้นใบเดียวกันจะได้จาก cache ทันที)"""
    if store not in STORES:
        raise ValueError(f"ไม่รู้จักร้าน {store}")
    name = re.sub(r"\s+", " ", str(name or "")).strip()
    if not name or len(name) > 150:
        raise ValueError("ชื่อการ์ดไม่ถูกต้อง")
    card = DeckEntry(name, 1)
    t = time.time()
    shop = STORES[store](Cache(0 if fresh else 30))
    shop.raise_errors = True
    listings = shop.fetch([card])
    return {"v": API_VERSION, "store": store, "card": name, "fetched_at": int(time.time()),
            "secs": round(time.time() - t, 2), "listings": [asdict(l) for l in listings]}


def fetch_bulk(store: str, names: list[str]) -> dict:
    """API ของ webapp: การ์ดหลายใบในครั้งเดียว (เฉพาะร้านที่มี bulk) — results เรียงตาม names"""
    if not hasattr(STORES.get(store), "bulk"):
        raise ValueError(f"ร้าน {store} ค้นหลายใบพร้อมกันไม่ได้")
    names = [re.sub(r"\s+", " ", n).strip() for n in names]
    if not 0 < len(names) <= 100 or any(not n or len(n) > 150 for n in names):
        raise ValueError("รายชื่อการ์ดไม่ถูกต้อง")
    res = STORES[store](Cache(0, False)).bulk([DeckEntry(n, 1) for n in names])
    return {"v": API_VERSION, "store": store, "fetched_at": int(time.time()),
            "results": [{"listings": [asdict(l) for l in ls], "more": more} for ls, more in res]}


def main(argv=None):
    ap = argparse.ArgumentParser(description="หา MTG singles ราคาถูกสุดจากร้านในไทย")
    ap.add_argument("decklist", help="ไฟล์ decklist (หรือ - เพื่ออ่านจาก stdin)")
    ap.add_argument("--stores", default=",".join(STORES), help="ร้านที่จะค้น (default: ทั้งหมด)")
    ap.add_argument("--shipping", default="50",
                    help="ค่าส่งต่อร้าน เช่น 50 หรือ sabai=40,fizzy=50,1stpick=60 (default 50)")
    ap.add_argument("--max-stores", type=int, help="จำกัดจำนวนร้านที่ซื้อ")
    ap.add_argument("--min-condition", default="MP", choices=list(COND_RANK),
                    help="สภาพการ์ดแย่สุดที่รับได้ (default MP)")
    ap.add_argument("--no-foil", action="store_true", help="ไม่เอาการ์ด foil")
    ap.add_argument("--include-basics", action="store_true", help="หา basic land ด้วย (default ข้าม)")
    ap.add_argument("--include-maybe", action="store_true", help="รวม maybeboard ด้วย")
    ap.add_argument("--exclude", default="", help="คำเพิ่มเติมที่จะไม่เอา (คั่นด้วย ,) เช่น 'showcase,borderless'")
    ap.add_argument("--allow-all", action="store_true",
                    help="ไม่กรอง art series / gold border / JPN / token ฯลฯ")
    ap.add_argument("--out", default="mtgdeal-out", help="โฟลเดอร์ output (default ./mtgdeal-out)")
    ap.add_argument("--urls", action="store_true", help="แสดงลิงก์สินค้า")
    ap.add_argument("--cache", type=float, default=30, help="cache ผลค้นหากี่นาที (0 = ปิด, default 30)")
    ap.add_argument("--json", action="store_true", help="พิมพ์ผลเป็น JSON")
    a = ap.parse_args(argv)

    text = sys.stdin.read() if a.decklist == "-" else open(a.decklist, encoding="utf-8").read()
    deck = parse_decklist(text, a.include_maybe)
    skipped = []
    if not a.include_basics:
        skipped = [c for c in deck if c.key in BASIC_LANDS]
        deck = [c for c in deck if c.key not in BASIC_LANDS]
    if not deck:
        sys.exit("decklist ว่าง")

    store_names = [s.strip().lower() for s in a.stores.split(",") if s.strip()]
    for s in store_names:
        if s not in STORES:
            sys.exit(f"ไม่รู้จักร้าน {s} (มี: {', '.join(STORES)})")
    shipping = parse_shipping(a.shipping, store_names)
    cache = Cache(a.cache)

    print(f"การ์ด {len(deck)} ชื่อ / {sum(c.qty for c in deck)} ใบ"
          + (f"  (ข้าม basic land: {', '.join(c.name for c in skipped)})" if skipped else ""), file=sys.stderr)

    listings: list[Listing] = []
    for s in store_names:
        t = time.time()
        print(f"  ค้น {STORE_LABEL[s]} ...", end="", flush=True, file=sys.stderr)
        got = STORES[s](cache).fetch(deck)
        print(f" {len(got)} รายการ ({time.time() - t:.1f}s)", file=sys.stderr)
        listings += got

    # filters
    excl = [] if a.allow_all else list(DEFAULT_EXCLUDE)
    excl += [e.strip().lower() for e in a.exclude.split(",") if e.strip()]
    max_rank = COND_RANK[a.min_condition]
    listings = [l for l in listings
                if COND_RANK[l.condition] <= max_rank
                and not (a.no_foil and l.foil)
                and not any(e in f"{l.title} {l.set_name}".lower() for e in excl)]

    result = optimize(deck, listings, shipping, a.max_stores)
    single = single_store_summary(deck, listings, shipping)

    if a.json:
        print(json.dumps({
            "total": result["total"], "cards_cost": result["cards_cost"],
            "stores": sorted(result["stores"]), "missing": result["missing"],
            "picks": [dict(asdict(p.listing), buy=p.qty) for p in result["picks"]],
        }, ensure_ascii=False, indent=2))
    else:
        report(deck, result, shipping, single, a.out, a.urls)


if __name__ == "__main__":
    main()
