from datetime import datetime
from io import BytesIO

from docx import Document
from openpyxl import load_workbook
from pypdf import PdfReader

from app.convoflow_artifacts import RENDERERS, make_report


def test_file_formats_produce_readable_content_and_literal_untrusted_text():
    thai = "เจ้าหน้าที่ตรวจสอบคำร้องเรียนและแจ้งกลับ"
    formula = '=HYPERLINK("https://not-a-link.invalid","click")'
    html = "<script>alert(1)</script>"
    report = make_report("รายงานลูกค้า & Support", datetime(2026, 11, 26, 13), "th", [
        {"text": thai, "message_ids": [23, 8]},
        {"text": formula, "message_ids": [17]},
        {"text": html, "message_ids": [9]},
    ])
    artifacts = {name: render(report) for name, render in RENDERERS.items()}

    md = artifacts["md"].decode()
    assert thai in md and "23, 8" in md and "&lt;script&gt;" in md
    html_export = artifacts["html"].decode()
    assert thai in html_export and html not in html_export and "&lt;script&gt;" in html_export

    word = Document(BytesIO(artifacts["docx"]))
    assert [p.text for p in word.paragraphs][3:5] == [thai, "รหัสข้อความต้นทาง: 23, 8"]

    workbook = load_workbook(BytesIO(artifacts["xlsx"]))
    sheet = workbook.active
    assert sheet["A3"].value == thai and sheet["B3"].value == "23, 8"
    assert sheet["A4"].value == formula and sheet["A4"].data_type == "s"

    document = PdfReader(BytesIO(artifacts["pdf"]))
    extracted = "".join(page.extract_text() for page in document.pages)
    assert "23, 8" in extracted and "ร้องเรียน" in extracted
