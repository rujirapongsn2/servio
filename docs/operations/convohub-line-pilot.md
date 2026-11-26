# เปิด LINE Inbox สำหรับทีมทดสอบ

1. เตรียม LINE Official Account สำหรับ Dev โดยเฉพาะ
2. จากโฟลเดอร์ `server` ตรวจ DDL ด้วย `uv run python -m scripts.install_convohub_line_schema` คำสั่งนี้อ่านเฉพาะนิยามตาราง
3. ยืนยันว่า `DATABASE_URL` ชี้ฐานข้อมูล Dev แล้วรัน `uv run python -m scripts.install_convohub_line_schema --apply` สคริปต์สร้างสองตารางใน transaction และรันซ้ำได้
4. ตั้ง `CONVOHUB_LINE_TEAM_ID` เป็น ID ของทีม Dev ที่จะเปิดใช้งาน
5. ตั้ง `CONVOHUB_S3_BUCKET` และ `CONVOHUB_S3_REGION` ให้ใช้ bucket ส่วนตัวของ Dev สำหรับบริการที่รองรับ S3 ให้ตั้ง `CONVOHUB_S3_ENDPOINT_URL` เป็น HTTPS ด้วย ให้สิทธิ์ get, put และ delete เฉพาะ prefix `convohub/line/` ผ่าน credential chain ของ AWS SDK เปิด Block Public Access หรือมาตรการเทียบเท่าของผู้ให้บริการ
6. Rebuild Backend และ Frontend ของ Dev เปิด **ช่องทางสนทนา → ตั้งค่า LINE** แล้วเลือกทีม บันทึก Channel ID, Secret และ Access Token เป็นฉบับร่าง กด **ตรวจการเชื่อมต่อ LINE** เพื่อค้น Bot User ID แล้วบันทึกอีกครั้ง
7. เปิด **รับข้อความ** แล้วบันทึก คัดลอก Webhook URL ไปที่ LINE Developers Console ของบัญชี Dev กด **Verify** และเปิด **Use webhook**
8. ส่งข้อความ 1:1 จากบัญชีทดสอบ แล้วกด **อัปเดตสถานะ** ใน Servio ตรวจว่าเวลารับข้อความปรากฏ เปิด ConvoHub รับช่วงจาก AI แล้วทดสอบตอบกลับและรับรูป JPG หรือ PNG

ป้าย **LINE รับข้อความแล้ว** หมายถึง LINE รับคำขอส่ง ผู้รับอาจยังไม่ได้รับหรืออ่าน เมื่อสถานะเป็น **ยังยืนยันการส่งไม่ได้** ให้ตรวจแชตก่อนส่งอีกครั้ง ระบบไม่ส่งซ้ำอัตโนมัติ

การยกเลิกส่งจาก LINE จะซ่อนรายการและสั่งลบไฟล์ หากลบไม่ได้ ให้ตรวจ log ของ Dev และทำความสะอาด bucket ตาม retention policy ตั้ง lifecycle ให้ครอบคลุม object versions หาก bucket เปิด versioning และกำหนดอายุข้อมูลสำหรับไฟล์ของช่องทางที่ถูกลบ

ระบบนำร่องรับข้อความใหม่แบบ 1:1 งาน AI และรูปทำต่อในโปรเซสหลังตอบ Webhook หากรีสตาร์ตระหว่างงาน ระบบเก็บข้อความที่รับแล้วและแสดงสถานะรูปหรือการส่งตามหลักฐานที่มี งานค้างไม่ถูกส่งหรือเรียก AI ซ้ำอัตโนมัติ
