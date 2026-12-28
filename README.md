# mtgdeal

หาการ์ด MTG จากร้านในไทย 8 ร้าน แล้วคำนวณแผนซื้อที่ราคารวม (รวมค่าส่ง) ต่ำสุด

Live: https://mtg-deal-finder.vercel.app

## Webapp

```bash
python3 server.py            # รันในเครื่อง → http://localhost:8787
npx vercel --prod            # deploy ขึ้น Vercel (ฟังก์ชันอยู่ที่ api/fetch.py, หน้าเว็บอยู่ที่ public/)
```

- browser เรียก `/api/fetch` ทั้ง 3 ร้านพร้อมกัน → ได้รายการสินค้าพร้อมรูป → คำนวณแผนถูกสุดใน browser
- เปลี่ยนค่าส่ง / สภาพ / foil / จำนวนร้าน แล้วผลอัปเดตทันทีโดยไม่ต้องค้นใหม่
- ผลแสดงเป็นหน้าแฟ้มการ์ดแยกร้าน กดการ์ดเพื่อไปหน้าสินค้า คัดลอกรายการแต่ละร้าน หรือดาวน์โหลด CSV
- สั่งซื้อจากแผนได้เลย:
  - **1st Pick / Yannick** (Shopify): ปุ่ม "สั่งซื้อทั้งหมด" เปิดหน้าชำระเงินพร้อมการ์ด printing/สภาพตรงตามแผน (Shopify cart permalink `/cart/<variant>:<qty>,…`)
  - **Sabai**: ปุ่ม "คัดลอก + เปิดหน้า import" คัดลอกรายการแล้วเปิด sabaicards.com/import ให้วาง
  - ร้านอื่น: คัดลอกรายการ + เปิดร้าน
- Sabai ค้นทั้งเด็คในครั้งเดียวผ่าน `/cart/import/preview` (≈0.3 วิ) ซึ่งคืนไม่เกิน 10 printing ที่ถูกสุดต่อใบ จึงค้นทีละใบเพิ่มเฉพาะตอนที่ 10 อันนั้นไม่พอ: สต็อกหลังกรองไม่ครบ, ล็อกอาร์ตไว้ หรือเปิดหน้าเลือกอาร์ต
- Vercel รันที่ region sin1 (สิงคโปร์) ใกล้ร้านในไทย

## CLI

```bash
python3 mtgdeal.py deck.txt                       # ค้นทุกร้าน ค่าส่งร้านละ 50฿
python3 mtgdeal.py deck.txt --urls                # แสดงลิงก์สินค้า
python3 mtgdeal.py deck.txt --max-stores 2        # ซื้อไม่เกิน 2 ร้าน
python3 mtgdeal.py deck.txt --shipping sabai=40,fizzy=50,1stpick=0   # 1stpick ไปรับเอง
python3 mtgdeal.py deck.txt --min-condition NM --no-foil
python3 mtgdeal.py deck.txt --exclude "showcase,borderless"
pbpaste | python3 mtgdeal.py -                    # อ่านจาก stdin
```

รองรับ decklist แบบ Arena / Moxfield / MTGO (`4 Card`, `4x Card`, `Card (SET) 123 *F*`, `SB: 2 Card`, หัวข้อ Deck/Sideboard/Commander)
ข้าม basic land กับ maybeboard โดย default (`--include-basics`, `--include-maybe`)

ผลลัพธ์อยู่ใน `mtgdeal-out/`:
- `plan.csv` — แผนซื้อทั้งหมด พร้อมลิงก์
- `sabai.txt`, `1stpick.txt`, `fizzy.txt` — รายการแยกร้านแบบ `จำนวน ชื่อการ์ด` สำหรับวางในหน้า import (1st Pick: Import Decklist to order ใช้ format นี้; Sabai: /import ยังไม่ได้ลอง) — หน้า import ของร้านอาจเลือก printing ไม่ตรงกับในแผน ถ้าอยากได้ใบที่ถูกสุดเป๊ะๆ ให้กดตามลิงก์ใน plan.csv
- `missing.txt` — ใบที่หาไม่ได้

## การทำงาน

| ร้าน | ดึงข้อมูลยังไง |
|---|---|
| Sabai Cards | ทั้งเด็คผ่าน `/cart/import/preview` + ค้นทีละใบผ่าน `/products/singles?search=` (Inertia JSON) เมื่อต้องการครบทุก printing |
| Fizzy | ค้นทีละใบผ่าน `api.fizzyhobbystore.com/api/v1/cards` (แยกราคาตามสภาพ NM/EX/VG/G) |
| 1st Pick | ส่งทั้ง decklist ทีเดียวผ่าน BinderPOS decklist API |
| Yannick The Gathering | Shopify: หน้า `/search?q=title:"…"` มี JSON stock ของแต่ละ variant ฝังอยู่ |
| Nox TCG | `/api/games/mtg/cards?q=&in_stock=true` |
| Tomorrow Lion | `/api/cards?q=` (เห็นแค่ listing หลักของแต่ละ printing) |
| Modcava | `/api/products?search=` (foil ดูจาก slug ที่ลงท้าย `-foil`) |
| Power9 Card Store | `/api/stock?grouped=true&withPrices=true&search=` (ราคาแยกตามสภาพ) |

Optimizer: ลองทุกชุดร้าน (8 ร้าน = 255 แบบ) แต่ละชุดเลือกใบที่ถูกสุดก่อน แล้วบวกค่าส่งของร้านที่ใช้จริง
เลือกชุดที่ **ได้การ์ดครบที่สุดก่อน** แล้วค่อยดูราคาถูกสุด (ผลลัพธ์ exact ไม่ใช่ heuristic)

หมายเหตุ
- Sabai ไม่บอกสภาพการ์ด → ถือว่า NM
- กรองออกโดย default: art series, gold border, World Championship, JPN, token ฯลฯ (`--allow-all` เพื่อปิด)
- ผลค้นหา cache ไว้ 30 นาทีที่ `~/.cache/mtgdeal` (`--cache 0` เพื่อปิด)
- ใช้ endpoint ภายในของเว็บร้าน ถ้าร้านเปลี่ยนเว็บอาจต้องแก้ class ของร้านนั้น
