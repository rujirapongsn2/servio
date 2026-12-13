# ConvoFlow

ConvoFlow เป็นเมนูใน Servio สำหรับสร้างและรัน workflow จากบทสนทนาที่ ConvoHub จัดเก็บ ตัวอย่างแรกคือรายงานข้อร้องเรียนจากห้อง LINE ที่เลือก ส่งผลสรุปไปยังระบบรับเรื่องตามเวลาที่กำหนด

## รุ่น Manual Run

ช่วงแรกเปิดให้ผู้มีสิทธิ์แก้ไขสร้าง workflow ส่วนตัวและใช้ช่อง LINE ที่เปิดใช้งานใน ConvoHub กด **Save draft** เพื่อบันทึก ใช้ **Save & run** เมื่อมีการแก้ไข หรือ **Run now** เมื่อรันฉบับที่บันทึกแล้ว รูปแบบกราฟในรุ่นนี้คือ **Manual Trigger → Channel Source → Time Range → Keyword** โดย Keyword เป็นตัวเลือก

ผลรันแสดงจำนวนข้อความที่ตรงและตัวอย่างสูงสุด 50 ข้อความ โดยให้ความสำคัญกับข้อความที่ผลสรุปอ้างถึง แล้วเติมด้วยข้อความล่าสุด เปิด **ข้อความต้นทาง** เพื่อไปยังแชตใน ConvoHub ผลรันเก็บ ID ของข้อความและตรวจสิทธิ์ต้นทางเมื่อเปิดดูอีกครั้ง ข้อความที่ถูกถอนจะหายจากตัวอย่าง ส่วนจำนวนที่นับได้ ณ เวลารันจะยังแสดงอยู่

ถ้า Dev ตั้ง `DATABASE_AUTO_INIT=false` ให้ใช้ `python -m scripts.install_convoflow_schema` จาก `server/` เพื่อดู DDL และใช้ `--apply` หลังยืนยันว่า `DATABASE_URL` ชี้ฐานข้อมูล Dev ตัวติดตั้งเพิ่มตาราง workflow และ run และรันซ้ำได้

ส่วนถัดไปของเอกสารคือแบบออกแบบสำหรับรุ่นที่รองรับหลายกิ่ง, Decision Model, Schedule และ Action

## Logic ในรุ่น Dev

เพิ่ม **Semantic Rule**, **Choice** หรือ **If/Else** หลัง Time Range หรือ Keyword แล้วเลือก output ของ node เพื่อเชื่อมไปยัง logic ถัดไป แต่ละกิ่งมีปลายทางได้หนึ่ง node และแต่ละ node มีทางเข้าหนึ่งเส้น กิ่งที่ยังไม่ได้ต่อดูผลได้ใน **ผลรันล่าสุด**

- **Semantic Rule** รับเกณฑ์ภาษาไทยหรืออังกฤษ เช่น “ลูกค้าแจ้งว่าสินค้าชำรุด” แล้วแยกเป็นตรงเกณฑ์ ไม่ตรงเกณฑ์ ยังตัดสินไม่ได้ หรือบริการตอบไม่สำเร็จ
- **Choice** จำแนกต่อห้องเป็นร้องเรียน ขอข้อมูลสินค้า ถามวิธีใช้สินค้า เรื่องอื่น ยังตัดสินไม่ได้ หรือบริการตอบไม่สำเร็จ
- **If/Else** เปรียบเทียบจำนวนข้อความในกิ่งที่รับเข้ากับค่าขั้นต่ำที่กำหนด เลือกกิ่งผลรันเพื่อเปิดข้อความต้นทาง

Logic และ Run Step อ่านรายการที่ตรงทั้งหมด เรียงเวลาล่าสุดก่อนและใช้ ID ตัดสินเมื่อเวลาเท่ากัน ประมวลผลชุดละ 500 ข้อความ แล้วรวมตามห้องก่อนประเมินกฎ กฎ If/Else ของรุ่นนี้ยังใช้ขอบเขต Dataset การตั้งจำนวนข้อความขั้นต่ำแยกจากจำนวนตัวอย่างบนจอ

Decision ใช้บริบทล่าสุดไม่เกิน 6 ข้อความต่อห้อง จำกัด 12 คำตัดสินและกรอบเวลา 18 วินาทีต่อรอบ Summary จำกัด 6 ครั้งต่อรอบ และใช้กรอบเวลารวมสำหรับ AI 60 วินาทีนับจากเริ่ม Logic หน้าผลรันแสดงจำนวนข้อความที่วิเคราะห์ไม่ครบแยกตามสาเหตุในแต่ละ node อย่าบวกจำนวนระหว่าง node เพราะข้อความเดียวอาจผ่านหลายขั้น ระบบงดส่งอัตโนมัติเมื่อผลเป็น partial หรือ failed

### ติดตั้งและกู้คืนงานตามเวลา (P1.2)

1. หยุดรับงานใหม่และรอให้ worker รุ่นเดิมจบงานก่อน ตรวจสอบว่า `DATABASE_URL` ชี้ฐานเป้าหมาย แนะนำ `DATABASE_AUTO_INIT=false` ระหว่างตรวจ DDL ใน `server/` ใช้ `python -m scripts.install_convoflow_schema` เพื่อตรวจ แล้วใช้ `python -m scripts.install_convoflow_schema --apply` เพื่อเพิ่มตาราง `convoflow_job_pages` ก่อนเปิด backend และ worker รุ่นใหม่
2. ตรวจ health ของ backend และ worker แล้วทดลอง schedule ที่ปิดการส่งจริง ดูจำนวนชุดที่บันทึกในแผงรันตามเวลา หนึ่งชุดบันทึกรหัสข้อความ ห้อง และดัชนีเงื่อนไขที่ตรง ไม่เก็บสำเนาเนื้อหาแชตใน checkpoint
3. ชุดที่บันทึกเสร็จจะถูกนำกลับมาใช้เมื่อ worker หยุดก่อนสร้าง Run หลัง lease 5 นาที worker จะนำงานนั้นกลับเข้าคิว การเตรียมข้อมูลที่ใช้เวลาถึง 90 วินาทีจะคืนงานเข้าคิวที่ขอบชุดถัดไป ตรวจสิทธิ์และการถอนข้อความอีกครั้งก่อนสรุปและบันทึกผล ข้อความมาช้าไม่เข้าสู่รอบที่ตรึงรหัสแล้ว
4. การบันทึก Run, ผูก Job กับ Run และล้าง checkpoint สำเร็จพร้อมกัน หาก process หยุดหลังจุดนี้ ให้ตรวจสถานะปลายทางและ receipt ก่อนตัดสินใจส่งใหม่ งานประเภทนี้จะแสดง interrupted และไม่เข้าคิวอ่านข้อมูลซ้ำ การกู้คืนระดับชุดยังไม่ครอบคลุมผลเรียก AI ที่ยังไม่บันทึก, manual run หรือข้อผิดพลาดที่จบเป็น failed
5. ก่อน rollback ให้ปิดตัวรับงานและตรวจว่าไม่มี Job ที่ยังอ้างถึง checkpoint ค้าง หากมีให้เก็บตารางและจบงานกับ worker รุ่นใหม่ก่อน เมื่อคิวว่างให้ย้อนโค้ดทั้ง backend, worker และ frontend ได้โดยคงตารางใหม่ไว้ ห้ามล้างประวัติการส่ง

Logic เรียก `/v1/workflow-logic` ผ่าน Decision Service เดิม ต้องอัปเดต native Decision Service และรันตัวติดตั้ง schema ของ ConvoFlow อีกครั้งเพื่อเพิ่มคอลัมน์บันทึกผลรายกิ่ง ประวัติรันเดิมยังเปิดได้

## LLM Summary ในรุ่น Dev

เพิ่ม **LLM Summary** หลัง Time Range, Keyword หรือหลัง output ของ Logic ที่ต้องการสรุป เลือกภาษาไทยหรืออังกฤษและระบุหัวข้อที่ต้องการเน้นได้ ผลรันแสดงข้อสรุปพร้อมลิงก์ไปยังข้อความต้นทางรายข้อ ระบบเปิดลิงก์ได้เฉพาะรหัสที่ตรงกับข้อความที่ส่งให้โมเดลในรอบนั้น

Node ใช้ `ENRICHMENT_MODEL` และค่า provider ของ Enrichment เดิม เมื่อรัน ระบบส่งเฉพาะข้อความในกิ่งที่เลือก สูงสุด 600 ตัวอักษรต่อข้อความและ 12,000 ตัวอักษรรวม ไม่ส่งไฟล์แนบ กิ่งที่ไม่ทำงานหรือไม่มีข้อความจะไม่เรียก LLM

ผลสรุปเก็บในประวัติ run เดิม ถ้าข้อความใดที่ใช้สรุปถูกถอนหรือเปิดดูไม่ได้ภายหลัง ระบบจะซ่อนผลสรุปของ node นั้น

## Schedule และ Action ในรุ่น Dev

หลังบันทึก Workflow ให้เปิด **รันตามเวลา** แล้วเลือกทุกวันหรือทุกสัปดาห์ ระบุเวลาท้องถิ่นและเขตเวลา IANA เช่น `Asia/Bangkok` ระบบลงคิวใน PostgreSQL ใช้เวลาของรอบเป็นเวลาสิ้นสุดขอบเขตข้อความ และแสดงรอบถัดไปกับผลรอบล่าสุดในหน้าเดียวกัน เมื่อแก้ Workflow หรือเปลี่ยนตาราง งานเก่าที่ค้างจะหมดสิทธิ์เริ่มหรือส่งรายงาน รอบที่เลยกำหนดเกิน 5 นาทีจะถูกข้าม

ต่อ **Action** จากกิ่ง **สรุปสำเร็จ** ของ **LLM Summary** แล้วเลือก Custom API ที่ผู้ตั้งค่ามีสิทธิ์ใช้ ปลายทางรองรับ HTTPS แบบ POST, PUT หรือ PATCH และใช้ versioned JSON body ที่อ้าง `{{args.report}}` สามารถใช้ `{{args.workflow_name}}` และ `{{args.message_count}}` ใน body ได้ URL, headers และ query ใช้ค่าคงที่จาก integration

กด **รันตอนนี้** เพื่อดูรายงานและค่าที่จะใส่ใน payload การส่งด้วยตนเองเริ่มเมื่อกด **ยืนยันส่ง** ตารางเวลาจะส่งด้วยเมื่อผู้ตั้งค่าเลือก **ส่งรายงานไปยัง integration จริงในแต่ละรอบ** ตัวรันตรวจสิทธิ์และรุ่น integration ใหม่ก่อนส่ง แต่ละ run มีบันทึกการส่งหนึ่งรายการพร้อม idempotency key ถ้าคำขอหมดเวลาหรือขาดการตอบรับ ระบบจะให้ตรวจที่ปลายทางก่อนส่งใหม่

ติดตั้ง schema ด้วย `python -m scripts.install_convoflow_schema --apply` ตามขั้นตอน Dev ด้านบน ตัวรันตามเวลารองรับ process แยกด้วย `python -m app.convoflow_worker` หรือเปิดบน Dev backend ด้วย `CONVOFLOW_WORKER_ENABLED=true` ให้ตรวจว่าตารางถูกติดตั้งก่อนเปิดตัวรันตามเวลา

## Artifacts ในรุ่น Dev

เพิ่ม node **Artifacts** แล้วต่อจากช่อง **เก็บไฟล์** ของ **LLM Summary** เลือกได้หลายรูปแบบพร้อมกัน ได้แก่ Markdown, DOCX, PDF, HTML และ XLSX ช่อง **สรุปสำเร็จ** ยังเชื่อมกับ Action ได้ใน Workflow เดียวกัน

แต่ละรอบที่ได้ผลสรุปจะบันทึกไฟล์พร้อมชื่อ Workflow เวลารัน และรหัสข้อความอ้างอิง ดาวน์โหลดได้จากผลรันหรือ **ไฟล์ที่บันทึก** ใน editor งานแบบตั้งเวลาก็เก็บไฟล์ตามแต่ละรอบ หากบางรูปแบบสร้างไม่สำเร็จ ระบบยังเก็บไฟล์ที่สร้างสำเร็จและแสดงชื่อรูปแบบที่ล้มเหลว

ไฟล์เก็บเป็นข้อมูล binary ใน PostgreSQL และจำกัด 1 MiB ต่อไฟล์ หลังข้อความถูกถอนหรือผู้ใช้เสียสิทธิ์เข้าถึงต้นทาง ระบบจะระงับการดาวน์โหลดไฟล์ของรอบนั้น PDF ฝัง Noto Sans Thai สำหรับอักษรไทยและละตินพร้อมการจัดวางอักขระด้วย HarfBuzz [ซอร์สฟอนต์และใบอนุญาต OFL](https://github.com/google/fonts/tree/295d6ec87389c5a08b4ed6f39d09aab5317fecce/ofl/notosansthai)

ติดตั้งตารางเก็บไฟล์ด้วย `python -m scripts.install_convoflow_schema --apply` และติดตั้ง Python dependencies ตาม `uv.lock` ก่อนเปิด frontend และ backend รุ่นใหม่

## พื้นที่ทำงานของ ConvoFlow

ใช้ **Editor** เพื่อแก้กราฟและตรวจรายการที่ต้องตั้งค่าก่อนรัน **Runs** เพื่อดูผลพร้อม revision และ **Files** เพื่อดาวน์โหลดไฟล์ที่เก็บไว้ ปุ่ม **Fit to view** แสดงทุก node ส่วนรายการ **Select node** พาไปยัง node ที่เลือก

ถ้าตารางเวลาเปิดอยู่ หน้า editor จะแจ้งก่อนบันทึกว่าตารางจะหยุด หลังบันทึก Schedule แสดง **Paused** จนกว่าจะเปิดต่อหรือปิดโดยตรง

## สิ่งที่ตรวจจาก InsightOCRv2

ตรวจ checkout ของ repository ต้นทางที่ commit `48a79d5`

| ส่วน | สิ่งที่พบ | แนวทางสำหรับ ConvoFlow |
| --- | --- | --- |
| Editor | Next.js ใช้ `@xyflow/react` รุ่น 12 พร้อม palette, node settings, handles, minimap และ run history | ใช้โครงหน้าและรูปแบบการต่อกิ่งเดียวกันบน `reactflow` รุ่น 11 ที่ Servio มีอยู่ ให้ UI แปลงข้อมูลเข้าและออกจาก workflow schema |
| Definition | Pydantic นิยาม nodes และ edges ส่วน SQLAlchemy เก็บกราฟเป็น JSONB และเก็บ definition snapshot ต่อ run | ใช้ schema แบบแยกตามชนิด node และกำหนด version เก็บ revision ที่ใช้จริงไว้กับ run |
| Execution | ตัวรันเรียง node แบบ topological และเลือกกิ่งด้วย `sourceHandle` โดยเก็บสถานะและผลราย node | ใช้ DAG และเก็บประวัติราย node แยก branch ที่ถูกเลือกจาก node ที่ข้าม และระบุ input ของแต่ละกิ่ง |
| Schedule | Celery Beat ตรวจทุก 30 วินาที `croniter` คำนวณรอบ ตัว dispatch ล็อกข้อมูลและตรวจ run ที่กำลังทำงาน Celery worker สำหรับ workflows แยกจากงานเอกสารและใช้ Redis | แยก worker ออกจาก API และใช้ PostgreSQL ที่ Servio มีอยู่เป็นคิวเริ่มต้น เก็บ run และเลื่อนรอบใน transaction เดียวกัน |

ไฟล์ต้นทางที่ตรวจ ได้แก่ [หน้า editor](https://github.com/rujirapongsn2/InsightOCRv2/blob/48a79d5/frontend/app/%28dashboard%29/workflows/%5Bid%5D/page.tsx), [workflow models](https://github.com/rujirapongsn2/InsightOCRv2/blob/48a79d5/backend/app/models/workflow.py), [workflow engine](https://github.com/rujirapongsn2/InsightOCRv2/blob/48a79d5/backend/app/services/workflow_engine.py) และ [scheduler tasks](https://github.com/rujirapongsn2/InsightOCRv2/blob/48a79d5/backend/app/tasks/workflow_tasks.py)

### ทางเลือกของตัวรัน

- ใช้ Celery, Redis และ Beat ตามต้นทาง เหมาะถ้าต้องแยกหลายคิวและกระจายงานจำนวนมาก แต่เพิ่มบริการและต้องจัดการกรณีบันทึก run ลง PostgreSQL สำเร็จแล้วส่งงานให้ broker ไม่สำเร็จ
- ใช้ worker แยกหนึ่งบริการและคิวใน PostgreSQL เก็บตารางเวลาและ run ที่รอทำงานในฐานเดียวกัน ใช้ `FOR UPDATE SKIP LOCKED` และเปลี่ยนสถานะ run เป็น `running` ใน transaction ที่รับงาน เหมาะกับขอบเขตแรกของ Servio ซึ่งมี PostgreSQL อยู่แล้ว ข้อแลกเปลี่ยนคือ worker ต้องจัดการ polling, lease และการกู้สถานะเอง

เลือกคิว PostgreSQL สำหรับระยะแรก ตัวรันรับ run ID จึงเปลี่ยนวิธีส่งงานได้ในภายหลังโดยไม่เปลี่ยน schema ที่ editor ใช้

## การใช้งาน

1. เปิด **ConvoFlow** จากเมนูหลัก หน้าแรกแสดงชื่อ workflow สถานะ รอบถัดไป และผลรันล่าสุด กด **สร้าง Workflow** เพื่อเปิด editor
2. เพิ่ม node จาก palette หรือปุ่ม **เพิ่ม node** ต่อกิ่งบน canvas และเลือก node เพื่อแก้ค่าใน inspector ใช้ป้ายชื่อกิ่งที่อธิบายผล เช่น **ร้องเรียน** หรือ **ไม่ตรงเงื่อนไข** บนจอเล็กเปิด inspector เป็น drawer
3. กด **บันทึกฉบับร่าง** เพื่อเก็บงานที่ยังต่อไม่ครบ กด **ทดสอบ** เพื่อดูตัวอย่างผล แล้วกด **เผยแพร่** เมื่อต้องการให้ฉบับนั้นใช้กับ **Run now** และตารางเวลา การแก้ฉบับร่างระหว่างรันไม่มีผลกับ run ที่เริ่มไปแล้ว
4. เปิด **รันตามเวลา** และตั้งความถี่ เวลา และเขตเวลา หน้า editor แสดงรอบถัดไปตามเขตเวลาที่เลือก
5. เปิด **ประวัติการรัน** เพื่อดู node ที่ทำงาน ถูกข้าม หรือล้มเหลว และดูรายงานพร้อมลิงก์ข้อความต้นทางตามสิทธิ์

## Node และการส่งข้อมูล

| Node | การตั้งค่าและผลลัพธ์ |
| --- | --- |
| Run now | ผู้ใช้เริ่ม run ผ่าน UI เริ่มเฉพาะเส้นทาง Manual Trigger |
| Schedule | เลือกความถี่และเขตเวลา IANA มีตัวเลือกเริ่มต้น `Asia/Bangkok` คำนวณรอบถัดไปด้วย `croniter` และเก็บเวลาเป็น UTC เริ่มเฉพาะเส้นทาง Schedule Trigger |
| Channel Source | เลือก ConvoHub Channel ทั้งช่อง หรือเจาะจงห้องภายในช่อง เช่น กลุ่ม LINE Chaiyo เก็บ channel ID และ conversation ID จาก registry และตรวจว่าห้องอยู่ในช่องนั้น |
| ช่วงเวลา | เลือกย้อนหลัง 1 หรือ 7 วันเป็นช่วง `[เวลารอบรัน - ระยะเวลา, เวลารอบรัน)` จากเวลาเดียวกันทั้ง run ถ้าต่อจาก Source โดยตรงให้กรองตั้งแต่ query เพื่อจำกัดข้อมูลที่ดึง |
| Keyword | กรองข้อความตามคำที่กำหนดโดยเลือกตรงทุกคำหรือตรงอย่างน้อยหนึ่งคำ รองรับข้อความภาษาไทยและเทียบอักษรอังกฤษแบบไม่สนตัวพิมพ์ |
| Semantic Rule | ให้ Decision Model ประเมินเกณฑ์ความหมาย เช่น ลูกค้าแจ้งว่าสินค้าชำรุด คืนผลตรงเกณฑ์ ไม่ตรงเกณฑ์ หรือยังตัดสินไม่ได้ แยกข้อผิดพลาดของบริการออกจากผลตัดสิน |
| Choice | จำแนกบทสนทนาทีละห้องจากข้อความในช่วงที่เลือก เช่น ร้องเรียน ขอข้อมูลสินค้า และถามวิธีใช้สินค้า แต่ละห้องเข้าหนึ่งกิ่ง หรือเข้า fallback เมื่อจัดประเภทไม่ได้ ส่งผลเป็นชุดห้องแยกตามกิ่งเพื่อสรุปครั้งเดียวต่อประเภท |
| Condition | เทียบค่าจาก node ก่อนหน้าด้วย operator ที่ระบุชนิด เช่น จำนวนผลมากกว่า 0 ส่งข้อมูลไปกิ่ง `true` หรือ `false` |
| LLM Summary | สรุปข้อความที่ผ่านเงื่อนไขโดยใช้ provider ของ Servio จำกัดขนาด input และเชื่อมข้อสรุปกลับไปยัง message IDs ที่ตัวรันตรวจได้ |
| Action | เลือก Custom API integration ที่ได้รับสิทธิ์ เลือก fields ที่จะส่ง และแสดงตัวอย่าง payload ก่อนรัน การทดสอบแสดง payload โดยไม่ส่งคำขอ |

Source อ่านข้อมูลผ่าน adapter ของ ConvoHub สำหรับ LINE ดึงจาก registry, ห้อง และข้อความของ LINE สำหรับ Team Agent resolve จาก registry ไปยัง Team Agent channel ก่อนอ่าน conversation store เดิม กิ่งต่าง ๆ ส่งต่อ reference ของข้อความ เวลาส่ง และข้อความที่จำเป็น ไฟล์แนบเริ่มจาก metadata และลิงก์ที่ตรวจสิทธิ์ผ่าน ConvoHub

## Decision Model และสิทธิ์

Servio มี `classify_conversation_topic` ใช้ `INTENT_DECISION_BASE_URL` อยู่แล้ว แต่ endpoint `/v1/conversation-topic` ใช้ taxonomy คงที่และรับข้อความลูกค้าหนึ่งข้อความต่อการเรียกหนึ่งครั้ง คำถามเกี่ยวกับสินค้าและวิธีใช้ยังอยู่ใน `general_inquiry` งานใหม่จึงต้องเพิ่มโปรไฟล์ workflow แบบมี version ใน Decision Service เพื่อรองรับชุดหมวด Choice และ Semantic Rule สำหรับบทสนทนา จำกัด input ตามงบของบริการและใช้เกณฑ์ confidence, probability และ margin ที่ทดสอบกับข้อความภาษาไทย แยก low confidence และ no match ไป fallback แยก timeout และ service failure ไป error รักษาโปรไฟล์ Intent Detection เดิม

เริ่ม Semantic Rule ด้วย Choice ที่มีคำตอบ `match`, `no_match` และ `uncertain` บน DecisionMaker ที่มีอยู่ ทดสอบความหมายและเกณฑ์คะแนนก่อนเปิดให้สร้างเกณฑ์เอง ตัว worker จำกัด concurrency เพื่อแบ่งความจุกับ Intent Detection ซึ่งปัจจุบันรับ inference ทีละงาน ใช้ [Choice](https://docs.typesafe.ai/primitives/choice.md) เป็นหลักการออกแบบชุดคำตอบ ส่วน API ที่เรียกจริงยังเป็น Decision Service ของ Servio

Workflow มีเจ้าของที่ตรวจสอบได้ Manual run ใช้สิทธิ์ของผู้รัน ส่วน Schedule ใช้สิทธิ์ของเจ้าของและตรวจซ้ำตอนดึงข้อมูลและก่อนส่ง Action ผู้ใช้ต้องมีทั้งสิทธิ์รันและสิทธิ์เข้าถึง source และ integration การอ้าง ID ห้องอย่างเดียวให้สิทธิ์เพิ่มไม่ได้ รายงาน ประวัติ และลิงก์ต้นทางต้องตรวจสิทธิ์อ่านตามแหล่งข้อมูลที่รวมอยู่ด้วย

Action ใช้ integration ที่ Servio จัดเก็บ credentials ฝั่งเซิร์ฟเวอร์ กำหนด payload จาก mapping ที่ตั้งไว้ใน node ข้อความลูกค้าและผล LLM เป็นข้อมูลใน payload โดยไม่สามารถกำหนดปลายทาง, headers หรือ credentials บันทึกสถานะส่งและ idempotency key ต่อ run และ node ถ้ายืนยันไม่ได้ว่าปลายทางรับรายการแล้ว ให้แสดงสถานะต้องตรวจสอบก่อนสั่งส่งใหม่

## ขอบเขต implementation

| ส่วน | หน้าที่ |
| --- | --- |
| `frontend/src/app/admin/convoflow/` | Workflow list, React Flow editor, inspector และ Run History |
| `/api/admin/convoflow` | CRUD, validate, publish, enqueue run และอ่านผล พร้อมตรวจสิทธิ์ |
| `server/app/convoflow/` | `validate_graph(definition)`, `load_source(actor, selection, window)` และ `execute_run(run_id)` ตัวรัน dispatch ไปยัง handler ของ node ที่รับ typed config และคืนผลกับกิ่งที่ถูกเลือก |
| PostgreSQL และ worker | เก็บ workflow, revision, schedule, run และ node result ใส่ unique key สำหรับรอบ Schedule ล็อกงานตอน claim และใช้ lease ตรวจ run ที่ worker หยุดไป |

Validation ฝั่งเซิร์ฟเวอร์ตรวจ cycle, node ID ซ้ำ, edge ที่อ้างถึง node หรือ branch ที่ไม่มีอยู่, trigger ที่ต่อไม่ถึง source และการต่อ input/output คนละชนิด เมื่อมีหลาย trigger ตัวรันเริ่มจาก trigger ของ run นั้นเท่านั้น เก็บเวลาอ้างอิงและ revision ณ ตอนสร้าง run ถ้ารอบก่อนยังทำงาน ให้ข้ามรอบใหม่และแสดงเหตุผลในประวัติ

## ลำดับพัฒนาและผลที่ต้องเห็นบน Dev

1. **Editor และ Manual Run** เปิดเมนูได้ สร้างและโหลด draft ได้ เลือก LINE ทั้งช่องหรือเฉพาะ Chaiyo ต่อ node ช่วงเวลาและ keyword แล้วกด Run now เห็นจำนวนข้อความและลิงก์กลับไป ConvoHub ทดสอบ scope ของห้อง ขอบเขต 1 และ 7 วัน และการปฏิเสธผู้ที่ไม่มี grant
2. **Logic และรายงาน** เพิ่ม Semantic Rule, Choice, Condition และ LLM Summary ทดสอบบทสนทนาภาษาไทยที่ต่างหมวด ข้อความกำกวม บริการไม่พร้อม กิ่งที่ถูกข้าม และอ้างอิงข้อความด้วย fake providers ก่อนทดสอบ Decision Service บน Dev
3. **Schedule และ Action** ตั้งรอบจาก UI ทดสอบเขตเวลา worker สองตัว การ restart และรอบซ้ำ ใช้ mock endpoint ตรวจ payload, timeout และผลลัพธ์กำกวม ยืนยันว่าโหมดทดสอบไม่ส่ง request ออก และไม่มี Action ซ้ำจากการรับงานพร้อมกัน
