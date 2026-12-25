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


def test_report_contract_six_formats_and_currency_totals(monkeypatch):
    import csv
    import zipfile
    from io import StringIO
    from app.convoflow_artifacts import compose_report, ReportTemplate

    monkeypatch.setenv("CONVOFLOW_REPORT_ORIGIN", "https://demo.invalid")
    rows = [{"group":group,"value":value} for group,value in (
        ("A · THB","8000.25"), ("B · THB","-100.15"), ("C · USD","42.75"))]
    data = dict(rows=rows, metric="sum", field="order_amount", input_ids=[1,2,3],
                points=[dict(text=row["group"],message_ids=[i+1]) for i,row in enumerate(rows)])
    report = compose_report("ยอดขาย", datetime(2026,12,15), "th", data,
        ReportTemplate(layout="executive", logo=True, header="v{revision} {workflow}", footer="N={inputs}"),
        columns=("channel","sum(order_amount)"), ranges=[(datetime(2026,12,13,17),datetime(2026,12,14,17))],
        zone="Asia/Bangkok", accounts=2, workflow_id=9, revision=7,
        citations={1:{"href":"/admin/convohub?line_channel_id=1&message_id=1"}})
    assert report.header == "v7 ยอดขาย" and report.footer == "N=3"
    assert report.context[0].endswith("2026-12-15 00:00:00+07:00")
    assert [item.split(" · ")[-1] for item in report.executive[1:]] == ["7900.10 THB","42.75 USD"]
    assert [size for _, _, size in report.bars] == [100,1,100]
    files = {fmt:renderer(report) for fmt,renderer in RENDERERS.items()}
    assert len(files) == 6
    parsed = list(csv.reader(StringIO(files["csv"].decode("utf-8-sig"))))
    book = load_workbook(BytesIO(files["xlsx"]))
    word = Document(BytesIO(files["docx"]))
    for i,row in enumerate(rows,1):
        assert parsed[i] == [row["group"],row["value"],str(i)]
        assert book.active.cell(i+2,2).value == float(row["value"])
        assert word.tables[0].cell(i,1).text == row["value"]
    pdf = PdfReader(BytesIO(files["pdf"]))
    text = "".join(page.extract_text() for page in pdf.pages)
    for value in ("8000.25","-100.15","42.75","7900.10"):
        assert all(value in content for content in (files["md"].decode(), files["html"].decode(), text))
    assert len(book.worksheets) == 3
    assert [c.hyperlink.target for c in book["ข้อมูลรายงาน"]["B"] if c.hyperlink] == [url for _,url in report.links]
    assert "word/media/image1.png" in zipfile.ZipFile(BytesIO(files["docx"])).namelist()
    assert b"<meter" in files["html"] and b"data:image/png" in files["html"]
    assert b"https://demo.invalid/admin/convohub" in files["md"]
    assert pdf.pages[0].get("/Annots")


def test_report_template_validation_and_csv_literals(monkeypatch):
    import csv
    from io import StringIO
    import pytest
    from app.convoflow_artifacts import ReportTemplate, report_origin

    for text in ("{secret}", "{workflow.__class__}", "{{workflow}}", "{inputs:03}"):
        with pytest.raises(ValueError):
            ReportTemplate(header=text)
    for url in ("http://example.invalid","https://user:pwd@example.invalid","https://example.invalid/redirect"):
        monkeypatch.setenv("CONVOFLOW_REPORT_ORIGIN",url)
        assert report_origin() == ""
    values = ["=1+2", " \t@SUM(1)", "+12", "-1+3", "\ufeff=4", 'ข้อความ, "ไทย"\nบรรทัดใหม่']
    report = make_report("test",datetime(2026,1,1),"th",[dict(text=v,message_ids=[9]) for v in values])
    output = RENDERERS["csv"](report)
    assert output.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(StringIO(output.decode("utf-8-sig"))))
    assert [r[0] for r in rows[1:]] == ["'"+v for v in values[:-1]] + [values[-1]]


def test_report_contract_distinct_groups_are_not_additive(monkeypatch):
    from app.convoflow_artifacts import compose_report, ReportTemplate
    monkeypatch.delenv("CONVOFLOW_REPORT_ORIGIN", raising=False)
    data = dict(metric="distinct", field="customer", input_ids=[1,2],
                rows=[dict(group="line:1",value=7),dict(group="whatsapp:2",value=6)],
                points=[dict(text="one",message_ids=[1]),dict(text="two",message_ids=[2])])
    report = compose_report("Contacts",datetime(2026,1,2),"en",data,
        ReportTemplate(layout="executive",chart=False),columns=("channel","distinct(customer)"),
        ranges=[(datetime(2026,1,1),datetime(2026,1,2))],zone="UTC",accounts=2,
        workflow_id=33,revision=2,citations={},workspace_id=11)
    assert report.executive == ("Executive summary","Highest distinct(customer) · line:1 = 7")
    assert not report.bars
    assert report.links == (("Run history","/admin/convoflow?history=33&workspace=11"),)
    assert b"<meter" not in RENDERERS["html"](report)
    assert len(load_workbook(BytesIO(RENDERERS["xlsx"](report))).worksheets) == 2


def test_period_unique_and_lossless_export_labels():
    from app.convoflow import Table
    from app.convoflow_artifacts import compose_report, ReportTemplate
    from app.convoflow_table import table_report

    node = Table(id="t", kind="table", x=0, y=0, group_by="date", field="customer",
                 metric="count", deduplicate="customer")
    facts = {i: dict(date=datetime(2026, 1, i), customer="A", sender=label)
             for i, label in enumerate(["AB", "A\x01B", r"A\u0001B"], 1)}

    def render(table):
        data, missing = table_report(table, list(facts), facts)
        assert not missing
        return compose_report("Daily", datetime(2026, 1, 4), "en", data,
                              ReportTemplate(layout="executive"), columns=(table.group_by, "count(customer)"),
                              ranges=[(datetime(2026, 1, 1), datetime(2026, 1, 4))], zone="UTC",
                              accounts=1, workflow_id=1, revision=1, citations={})

    daily = render(node)
    assert [r["value"] for r in daily.table] == [1, 1, 1]
    assert daily.executive[-1] == "Unique customers in period · 1"
    assert render(node.model_copy(update={"deduplicate": "none"})).executive[-1] == "Total count(customer) · 3"
    groups = render(node.model_copy(update={"group_by": "sender"}))
    labels = {r["group"] for r in groups.table}
    assert labels == {"AB", r"A\u0001B", r"A\\u0001B"}
    assert all(label in RENDERERS["csv"](groups).decode() for label in labels)


def test_xlsx_keeps_repeating_averages_numeric():
    from app.convoflow import Table
    from app.convoflow_artifacts import ReportTemplate, compose_report
    from app.convoflow_table import table_report

    node = Table(id="t", kind="table", x=0, y=0, group_by="sender", field="characters", metric="average")
    facts = {i: dict(sender="A", characters=size) for i, size in enumerate((3, 3, 4), 1)}
    data, _ = table_report(node, list(facts), facts)
    report = compose_report("Average", datetime(2026, 1, 4), "en", data, ReportTemplate(),
                            columns=("sender", "average(characters)"), zone="UTC", accounts=1, workflow_id=1,
                            ranges=[(datetime(2026, 1, 1), datetime(2026, 1, 4))], revision=1, citations={})
    cell = load_workbook(BytesIO(RENDERERS["xlsx"](report))).active["B3"]
    assert cell.data_type == "n" and cell.value == 3.33333333333333
