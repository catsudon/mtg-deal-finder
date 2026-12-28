"""Vercel Python function: GET /api/fetch?store=sabai&card=Lightning%20Bolt[&fresh=1]

ร้านที่มี bulk (Sabai): GET /api/fetch?store=sabai&cards=A|B|C (ไม่เกิน 100 ใบ)

หนึ่ง request = การ์ดหนึ่งใบจากร้านเดียว เพื่อให้ Vercel CDN cache ต่อใบได้ และใช้ร่วมกันทุกคน
(Cache-Control: s-maxage) — browser ก็ cache ซ้ำอีกชั้น (max-age)"""
import json
import os
import sys
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import mtgdeal  # noqa: E402

# s-maxage: fresh 30 min at the CDN; stale-while-revalidate: up to 3 h more the CDN answers instantly
# with the old copy and refreshes it with ONE background request → shops see ~1 request per card per 30 min
CACHE_OK = "public, max-age=600, s-maxage=1800, stale-while-revalidate=10800"
CACHE_FRESH = "public, max-age=600, s-maxage=600"


def run(path: str):
    """-> (status, dict, cache-control)  ใช้ร่วมกับ server.py"""
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
    get = lambda k: (qs.get(k) or [""])[0]
    fresh = bool(get("fresh"))
    try:
        if get("cards"):
            body = mtgdeal.fetch_bulk(get("store"), get("cards").split("|"))
        else:
            body = mtgdeal.fetch_card(get("store"), get("card"), fresh=fresh)
        return 200, body, CACHE_FRESH if fresh else CACHE_OK
    except ValueError as e:
        return 400, {"error": str(e)}, "no-store"
    except Exception as e:
        traceback.print_exc()
        return 502, {"error": f"ดึงข้อมูลจากร้านไม่สำเร็จ: {e}"}, "no-store"


def respond(h: BaseHTTPRequestHandler, status, body, cache):
    data = json.dumps(body, ensure_ascii=False).encode()
    h.send_response(status)
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", cache)
    h.end_headers()
    h.wfile.write(data)


STALE_PAGE = (409, {"error": "เว็บเพิ่งอัปเดต กรุณารีเฟรชหน้า (Ctrl+Shift+R หรือปัดลงบนมือถือ) แล้วค้นใหม่",
                     "v": mtgdeal.API_VERSION}, "no-store")


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        respond(self, *run(self.path))

    def do_POST(self):  # pages loaded before the GET/caching update still POST here
        respond(self, *STALE_PAGE)
