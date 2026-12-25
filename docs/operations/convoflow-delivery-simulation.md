# ConvoFlow P6.1 · จำลองการส่งหลายปลายทาง

สถานะ 2026-12-15 ทดสอบด้วยข้อมูลจำลองเท่านั้น ทุกปลายทางในหน้านี้สร้าง payload ในหน่วยความจำ ไม่มีการเรียก provider หรือสร้างงานจริงใน Inbox ระบบเก็บผลจำลองในฐานทดสอบแยกจากใบรับการส่งจริง

## วิธีทดลอง

1. ใช้ฐานทดสอบแยกที่ติดตั้ง Core และ ConvoHub Registry แล้ว จากโฟลเดอร์ server ติดตั้ง schema ด้วย `python -m scripts.install_convoflow_schema --apply` และตรวจด้วย `python -m app.schema_preflight` ตัวติดตั้งเพิ่มตาราง `convoflow_simulation_receipts`
2. ตั้ง `CONVOFLOW_SIMULATION_WORKSPACE` เป็นเลข Workspace ทดสอบที่มีสิทธิ์ เช่น 11 ในชุด fixture แล้วเริ่ม backend ที่รับค่านี้ ค่าเริ่มต้นไม่เปิดให้ Workspace ใด การลบตัวแปรและเริ่ม backend ใหม่ปิดการจำลองโดยเก็บผลเดิมไว้
3. เปิด ConvoFlow ของ Workspace ทดสอบ ต่อ Table หรือ Summary ทาง success เข้ากับ Action เลือก **จำลองการส่ง** แล้วเลือกปลายทาง ต้องล้าง Custom API จริงก่อน เลือก Table หากต้องการทดสอบโดยไม่เรียกโมเดล
4. ถ้าใช้ไฟล์ ให้ต่อ Artifacts จากทางออก artifacts ของ Table หรือ Summary ตัวเดียวกันและเลือกชนิดไฟล์ตามตาราง บันทึก workflow แล้วรันเพื่อดูตัวอย่าง
5. ในผลรันกด **จำลองการส่ง** ตรวจผลแยกปลายทาง จากนั้นกด **ลองใหม่เฉพาะที่ส่งได้** และ **ตรวจผลเดิม** ตามกรณี T11 การเปิดผลรันเดิมและกดจำลองอีกครั้งจะอ่านผลเดิมตามรหัส run เดิม การรัน workflow ใหม่เป็นคนละชุด
6. คำสั่ง `scripts/omnichannel-browser-smoke.sh` เปิดการจำลองในฐานชั่วคราวเอง ทดสอบทั้ง 390 และ 1366 px กรณี API ดู [ชุดทดสอบ](../../server/tests/test_convoflow_simulation.py) ร่วมกับ [วิธีตั้งค่าฐานทดสอบ](convoflow-m1-fixture.md)

## ขอบเขตปลายทาง

| รหัส fixture | ข้อมูลที่สร้าง | ผลจำลองครั้งแรก |
|---|---|---|
| line_text, line_flex | ข้อความหรือ Flex bubble ไปยังกลุ่มภายใน | accepted |
| wa_text | ตอบลูกค้านอกช่วงที่ fixture อนุญาต | restricted ไม่มีการพยายามส่ง |
| wa_template | template ชื่อ report_th พร้อมตัวแปร | accepted |
| wa_document | อ้างไฟล์ PDF ในผลรันเดียวกัน | accepted |
| email | To, CC, subject และ HTML ที่ escape ข้อมูล | retryable |
| email_xlsx | Email พร้อมไฟล์ XLSX ในผลรันเดียวกัน | accepted |
| web_chat | ข้อความเฉพาะห้อง demo-room | accepted |
| webhook | JSON แปลง report → summary, message_count → count, workflow_name → title | unconfirmed จำลองหมดเวลาหลังรับข้อมูล |
| task, notification | ชื่องานและรายละเอียดส่งให้ทีมจำลอง | accepted |
| artifact | อ้าง PDF จาก Artifacts พร้อมขนาดและลายนิ้วมือไฟล์ | accepted |

ผู้ส่ง ผู้รับ ห้อง template และ mapping อยู่ใน [รายการจำลองของ server](../../server/app/convoflow_simulation.py) ค่าจำกัดและผลลัพธ์เป็นเงื่อนไขสำหรับการทดสอบ คำว่า accepted หมายถึงปลายทางจำลองรับคำขอเท่านั้น หลังกด **ตรวจผลเดิม** wa_template เปลี่ยนเป็น read และ wa_document เป็น delivered เพื่อทดลองผู้ให้บริการที่ยืนยันได้ถึงระดับนั้น

## สัญญาและการกู้คืน

- ภายใต้ `/api/admin/convoflow` ใช้ GET `/simulation-destinations?workspace_id=11&channel_id=1` เลือกปลายทาง ถ้า workflow เป็นของ Workspace โดยตรงให้ละ channel_id
- Action เก็บ simulation เป็นรายการคู่ id และ version รุ่นผูกกับ Workspace ช่องทางเจ้าของ workflow และการตั้งค่าจำลอง ระบบตรวจตอนบันทึกและก่อนจำลอง ปฏิเสธเป้าหมายซ้ำ การระบุปลายทางจริงร่วมกัน การสลับบัญชี และไฟล์คนละกิ่ง
- POST `/workflows/{workflow_id}/runs/{run_id}/simulate` รับ operation ค่า simulate, retry หรือ reconcile และ action_id เมื่อ run มีหลาย Action ก่อนทำงานตรวจสิทธิ์ผู้เรียก รุ่น workflow บัญชีต้นทาง หลักฐานที่ยังเปิดได้ และไฟล์ใน run ล็อกแถว run เพื่อกันการกดพร้อมกัน
- เก็บหนึ่งใบรับต่อ run และปลายทาง ใช้ key เดิมเมื่อ retry เฉพาะ retryable ส่วน unconfirmed ใช้ reconcile เพื่อตรวจคำขอเดิมโดยไม่เพิ่มจำนวนครั้ง เมื่อไฟล์หายจะย้อนธุรกรรมทั้งชุด บันทึก blocked ใน audit แยก ข้อมูลรับส่ง เนื้อไฟล์ และ secret ไม่อยู่ในใบรับหรือ audit ของตัวจำลอง
- Preview และ Run Step ไม่สร้างใบรับ ปฏิเสธการเรียก /deliver หรือกำหนด Schedule ให้ส่งจริงจาก simulation ระบบส่ง Custom API เดิมยังมีอยู่และใช้สิทธิ์เดิม แยกจากเส้นทางนี้

## งานถัดไป

[P6.2 รายงานและไฟล์](convoflow-report-artifacts.md) รองรับหกรูปแบบรวม CSV บนข้อมูลจำลองแล้ว [P6.3 การส่งหลายปลายทาง](convoflow-multi-destination.md) ผ่านบนฐานทดสอบแล้ว ส่วน P6.4 ยังต้องพัฒนาการแสดงผู้ส่งผู้รับและอนุมัติผู้รับจริง แม่แบบต่อ Workspace และตรวจ T11–T12 ครบทุกเส้นทาง การผ่าน fixture นี้ยังไม่ปิด Phase 6 หรือ M2
