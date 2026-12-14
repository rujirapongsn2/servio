# P4.5 · ผลทดสอบ ConvoFlow ด้วยข้อมูลจำลอง

ใช้ผลตอบจำลองที่จงใจใส่ข้อผิดพลาด ผ่านตัวตรวจข้อมูลจริงของ Extract ไม่ได้เรียกโมเดลจริง ตัวเลขใช้ทดสอบเครื่องมือวัดเท่านั้น ป้ายกำกับรอผู้รับผิดชอบยืนยัน

ชุดทดสอบ 81 กรณี · prompt business-1 · schema 1

## สถานะการตรวจ

- valid 37
- uncertain 41
- invalid 2
- unavailable 1

ต้องตรวจเพิ่ม 44/81 (54.3%) นับทุกผลที่ไม่ใช่ valid รวมกรณีที่ควรงดตอบ ไม่ใช่จำนวนงานค้างจริงใน Workspace ทุกรายการที่ต้องการลงยอดยังต้องผ่านคนอนุมัติ

## การตรวจพบข้อมูล

ผลบวกหมายถึงควรสกัดข้อมูลได้ เทียบกับผล valid โดยแยกความถูกต้องของค่าไปวัดรายฟิลด์ Precision = TP/(TP+FP) และ Recall = TP/(TP+FN) เครื่องหมาย — หมายถึงตัวหารเป็นศูนย์

| กลุ่ม | N | TP | FP | FN | TN | Precision | Recall | ตรวจเพิ่ม |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| ทั้งหมด | 81 | 36 | 1 | 6 | 38 | 97.3% | 85.7% | 54.3% |
| en | 41 | 17 | 0 | 4 | 20 | 100.0% | 81.0% | 58.5% |
| mixed | 1 | 1 | 0 | 0 | 0 | 100.0% | 100.0% | 0.0% |
| th | 39 | 18 | 1 | 2 | 18 | 94.7% | 90.0% | 51.3% |
| complaint | 4 | 2 | 0 | 0 | 2 | 100.0% | 100.0% | 50.0% |
| custom | 4 | 2 | 0 | 0 | 2 | 100.0% | 100.0% | 50.0% |
| customer | 4 | 2 | 0 | 0 | 2 | 100.0% | 100.0% | 50.0% |
| entity | 4 | 2 | 0 | 0 | 2 | 100.0% | 100.0% | 50.0% |
| feedback | 6 | 2 | 0 | 0 | 4 | 100.0% | 100.0% | 66.7% |
| follow_up | 4 | 2 | 0 | 0 | 2 | 100.0% | 100.0% | 50.0% |
| intent | 4 | 2 | 1 | 0 | 1 | 66.7% | 100.0% | 25.0% |
| lead | 4 | 1 | 0 | 1 | 2 | 100.0% | 50.0% | 75.0% |
| order | 25 | 9 | 0 | 5 | 11 | 100.0% | 64.3% | 64.0% |
| product | 4 | 2 | 0 | 0 | 2 | 100.0% | 100.0% | 50.0% |
| quality | 4 | 2 | 0 | 0 | 2 | 100.0% | 100.0% | 50.0% |
| sentiment | 6 | 4 | 0 | 0 | 2 | 100.0% | 100.0% | 33.3% |
| service_request | 4 | 2 | 0 | 0 | 2 | 100.0% | 100.0% | 50.0% |
| summary | 4 | 2 | 0 | 0 | 2 | 100.0% | 100.0% | 50.0% |

## จำแนกประเภทเทียบกับกรณีอื่นในงานเดียวกัน

| ประเภท | TP | FP | FN | Precision | Recall |
|---|---:|---:|---:|---:|---:|
| intent.return | 1 | 0 | 0 | 100.0% | 100.0% |
| intent.sales | 0 | 1 | 0 | 0.0% | — |
| intent.shipping | 1 | 0 | 0 | 100.0% | 100.0% |
| sentiment.negative | 1 | 0 | 1 | 100.0% | 50.0% |
| sentiment.positive | 2 | 1 | 0 | 66.7% | 100.0% |
| complaint.high | 1 | 0 | 1 | 100.0% | 50.0% |
| complaint.medium | 0 | 1 | 0 | 0.0% | — |
| product.interest | 1 | 0 | 0 | 100.0% | 100.0% |
| product.quote | 1 | 0 | 0 | 100.0% | 100.0% |
| lead.qualified | 1 | 0 | 0 | 100.0% | 100.0% |
| lead.unqualified | 0 | 0 | 1 | — | 0.0% |
| order.amend | 1 | 0 | 0 | 100.0% | 100.0% |
| order.cancel | 1 | 0 | 0 | 100.0% | 100.0% |
| order.complete | 1 | 0 | 0 | 100.0% | 100.0% |
| order.confirm | 3 | 0 | 5 | 100.0% | 37.5% |
| order.inquiry | 1 | 0 | 0 | 100.0% | 100.0% |
| order.interest | 1 | 0 | 0 | 100.0% | 100.0% |
| order.proposal | 1 | 0 | 0 | 100.0% | 100.0% |

## ความถูกต้องรายฟิลด์

นับทุกกรณีที่มีฟิลด์ในเฉลยหรือในผลจริง ค่าที่หายหรือเกินนับผิด เทียบรายการสินค้าทั้งชุดตาม SKU ราคาใช้ Decimal ข้อความเทียบตรงตัว

| ฟิลด์ | ถูก/ทั้งหมด | Accuracy |
|---|---:|---:|
| complaint.issue | 2/2 | 100.0% |
| complaint.severity | 1/2 | 50.0% |
| custom.value | 2/2 | 100.0% |
| customer.name | 2/2 | 100.0% |
| entity.name | 2/2 | 100.0% |
| entity.value | 2/2 | 100.0% |
| feedback.csat | 2/2 | 100.0% |
| follow_up.description | 2/2 | 100.0% |
| intent.value | 2/3 | 66.7% |
| lead.qualification | 1/2 | 50.0% |
| lead.reason | 1/2 | 50.0% |
| order.currency | 9/14 | 64.3% |
| order.intent | 9/14 | 64.3% |
| order.items.quantity | 5/10 | 50.0% |
| order.items.sku | 5/10 | 50.0% |
| order.items.unit_price | 5/10 | 50.0% |
| order.reference | 9/14 | 64.3% |
| product.intent | 2/2 | 100.0% |
| product.sku | 2/2 | 100.0% |
| quality.passed | 2/2 | 100.0% |
| quality.reason | 2/2 | 100.0% |
| sentiment.sentiment | 3/4 | 75.0% |
| service_request.description | 2/2 | 100.0% |
| summary.value | 2/2 | 100.0% |

## รายการคลาดเคลื่อน

| ID | ผล | ประเภท | ฟิลด์ |
|---|---|---|---|
| intent-th-absent | valid | fp | value |
| sentiment-en | valid | field | sentiment |
| complaint-th | valid | field | severity |
| lead-en | uncertain | fn | qualification, reason |
| order-stale | uncertain | fn | currency, intent, items.quantity, items.sku, items.unit_price, reference |
| order-citation | invalid | fn | currency, intent, items.quantity, items.sku, items.unit_price, reference |
| order-outage | unavailable | fn | currency, intent, items.quantity, items.sku, items.unit_price, reference |
| order-malformed | invalid | fn | currency, intent, items.quantity, items.sku, items.unit_price, reference |
| order-unrelated | uncertain | fn | currency, intent, items.quantity, items.sku, items.unit_price, reference |

## ข้อมูลที่ใช้ทดสอบ

- [convoflow_gold.jsonl](../../server/tests/fixtures/convoflow_gold.jsonl) · SHA-256 `02d241c252c7f1545072f0bc14b5df4d4766e2800e45053d2fb59b16d764d1d2`
- [convoflow_mock.jsonl](../../server/tests/fixtures/convoflow_mock.jsonl) · SHA-256 `8c2cb60376e7f8920d748bce6fa2d11d1715d586bf7b5360d871a19fcbd9e3fb`
