"""Stored ConvoFlow report files and format renderers."""
import base64
import csv
import os
from collections import defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import cached_property
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
from datetime import datetime, timezone
from html import escape
from io import BytesIO, StringIO
from pathlib import Path
import re
from typing import Literal

from docx import Document
from docx.shared import Inches
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from openpyxl.drawing.image import Image
from openpyxl.formatting.rule import DataBarRule
from pydantic import BaseModel, ConfigDict, Field, field_validator
from fpdf import FPDF
from fpdf.fonts import FontFace
from fpdf.enums import XPos, YPos
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from sqlalchemy import JSON, ForeignKey, LargeBinary, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.orm_models import Base

ArtifactFormat = Literal["md", "docx", "pdf", "html", "xlsx", "csv"]
MIME_TYPES = {
    "csv": "text/csv; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
    "html": "text/html; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
FILENAME = "convoflow-report"
MAX_FILE_BYTES = 1_048_576
THAI_PDF_FONT = Path(__file__).resolve().parent / "assets" / "convoflow" / "NotoSansThai.ttf"

# Ignore control characters that are unsupported by XML-based office formats.
INVALID_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


class ArtifactFile(Base):
    __tablename__ = "convoflow_artifacts"

    run_id: Mapped[int] = mapped_column(ForeignKey("convoflow_runs.id", ondelete="CASCADE"), primary_key=True)
    format: Mapped[str] = mapped_column(String(4), primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary)


LOGO = THAI_PDF_FONT.with_name("servio.png")
VARIABLES = ("workflow", "period", "revision", "generated", "inputs")
MAX_LINKS = 25


class ReportTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    layout: Literal["standard", "executive"] = "standard"
    header: str = Field("", max_length=160)
    footer: str = Field("", max_length=160)
    logo: bool = False
    chart: bool = True

    @field_validator("header", "footer")
    @classmethod
    def known_tokens(cls, value):
        remaining = value
        for key in VARIABLES:
            remaining = remaining.replace("{" + key + "}", "")
        if "{" in remaining or "}" in remaining or INVALID_TEXT.search(value):
            raise ValueError("Allowed report variables: " + ", ".join(VARIABLES))
        return " ".join(value.splitlines())


class WorkspaceTemplate(Base):
    """A named report template of one Workspace. Workflows copy it, so later edits never change a saved revision."""
    __tablename__ = "convoflow_report_templates"
    __table_args__ = (UniqueConstraint("workspace_id", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(index=True)
    name: Mapped[str] = mapped_column(String(60))
    template: Mapped[dict] = mapped_column(JSON)
    updated_by: Mapped[int]
    updated_at: Mapped[datetime]


@dataclass(frozen=True)
class Report:
    name: str
    at: str
    language: str
    points: tuple[tuple[str, str], ...]
    table: list[dict] | None = None
    columns: tuple[str, str] | None = None

    header: str = ""
    footer: str = ""
    logo: bool = False
    context: tuple[str, ...] = ()
    executive: tuple[str, ...] = ()
    links: tuple[tuple[str, str], ...] = ()
    chart: bool = False
    money: bool = False

    def tr(self, th, en):
        return th if self.language == "th" else en

    @cached_property
    def bars(self):
        if not self.chart or not self.table:
            return ()
        groups = defaultdict(list)
        for row in self.table:
            currency = row["group"].rsplit(" · ", 1)[-1] if self.money else ""
            groups[currency].append((row["group"], Decimal(str(row["value"]))))
        result = []
        for values in groups.values():
            top = sorted(values, key=lambda pair: abs(pair[1]), reverse=True)[:5]
            scale = max(abs(value) for _, value in top) or 1
            result.extend((label, str(value), int(100 * abs(value) / scale)) for label, value in top)
        return tuple(result)

    @property
    def references(self) -> str:
        return "รหัสข้อความต้นทาง" if self.language == "th" else "Source message IDs"

    @property
    def item_heading(self) -> str:
        return "ผลสรุป" if self.language == "th" else "Summary"


def make_report(name: str, at: datetime, language: str, points: list[dict]) -> Report:
    return Report(
        name=INVALID_TEXT.sub("", name).replace("\r", " ").replace("\n", " "),
        at=at.strftime("%Y-%m-%d %H:%M UTC"),
        language=language,
        points=tuple((INVALID_TEXT.sub("", point["text"]).replace("\r\n", "\n").replace("\r", "\n"),
                      ", ".join(str(key) for key in point["message_ids"])) for point in points),
    )


def markdown_text(value: str) -> str:
    text = " ".join(value.splitlines())
    return re.sub(r"([\\`*_\[\]()#!|])", r"\\\1", escape(text, quote=False))


def report_origin():
    # Never derive exported URLs from an incoming Host header.
    value = os.getenv("CONVOFLOW_REPORT_ORIGIN", "").rstrip("/")
    try:
        url = urlsplit(value)
        if (url.scheme == "https" and url.hostname and not url.username and not url.password
                and not url.path and not url.query and not url.fragment
                and re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?", value)):
            return value
    except ValueError:
        pass
    return ""


def compose_report(name, at, language, data, template, *, columns, ranges, zone, accounts,
                   workflow_id, revision, citations, workspace_id=None):
    report = make_report(name, at, language, data["points"])
    local = ZoneInfo(zone)

    def instant(t):
        return t.replace(tzinfo=timezone.utc).astimezone(local).isoformat(sep=" ", timespec="seconds")

    period = " / ".join(f"{instant(a)} – {instant(b)}" for a, b in ranges)
    inputs = len(data["input_ids"])
    fields = dict(workflow=report.name, period=period, revision=str(revision), generated=report.at, inputs=str(inputs))

    def expand(line):
        return re.sub(r"\{(\w+)\}", lambda m: fields[m[1]], line)

    tr = report.tr
    context = (tr("ช่วงรายงาน (ไม่รวมเวลาสิ้นสุด)", "Period (end exclusive)") + f" · {zone}\n{period}", f"Workflow #{workflow_id} · v{revision} · "
               + tr(f"บัญชี {accounts}/{accounts} · หลักฐาน {inputs} ข้อความ",
                    f"Accounts {accounts}/{accounts} · {inputs} input messages"))
    rows = data.get("rows", [])
    # Escape literal backslashes too so a real control and its printed escape
    # cannot collapse to the same label. Preserve the original evidence keys.
    if any(INVALID_TEXT.search(row["group"]) for row in rows):
        def label(value):
            return INVALID_TEXT.sub(lambda m: f"\\u{ord(m[0]):04x}", value.replace("\\", "\\\\"))
        rows = [{**row, "group": label(row["group"])} for row in rows]
    if columns and language == "th":
        dimensions = {"channel":"ช่องทาง", "sku":"สินค้า", "date":"วันที่", "status":"สถานะ",
                      "sender":"ผู้ส่ง", "message_type":"ประเภทข้อความ"}
        measures = {"order_amount":"ยอดสั่งซื้อ", "order_count":"จำนวนคำสั่งซื้อ", "order_quantity":"จำนวนสินค้า"}
        columns = (dimensions.get(columns[0], columns[0]), measures.get(data["field"], columns[1]))
    highlights = []
    if template.layout == "executive":
        highlights.append(tr("สรุปผู้บริหาร", "Executive summary"))
        if not rows:
            highlights.extend(text for text, _ in report.points[:3])
        elif "period_unique" in data:
            subject = (tr("ลูกค้าไม่ซ้ำตลอดช่วง", "Unique customers in period")
                       if data["deduplicate"] == "customer" else
                       tr("บทสนทนาไม่ซ้ำตลอดช่วง", "Unique conversations in period"))
            highlights.append(f'{subject} · {data["period_unique"]}')
        elif data["metric"] in ("sum", "count") and not data.get("deduplicate"):
            totals = defaultdict(Decimal)
            for row in rows:
                currency = row["group"].rsplit(" · ", 1)[-1] if data["field"] == "order_amount" else ""
                totals[currency] += Decimal(str(row["value"]))
            for unit, total in sorted(totals.items()):
                highlights.append(f'{tr("รวม", "Total")} {columns[1]} · {total} {unit}'.rstrip())
        else:
            # Distinct counts, minima and averages are not additive across groups.
            best = max(rows, key=lambda row: Decimal(str(row["value"])))
            highlights.append(f'{tr("สูงสุด", "Highest")} {columns[1]} · {best["group"]} = {best["value"]}')
    origin = report_origin()
    history = f"{origin}/admin/convoflow?history={workflow_id}"
    if workspace_id:
        history += f"&workspace={workspace_id}"
    links = [(tr("ประวัติการรัน", "Run history"), history)]
    links.extend((str(key), origin + value["href"]) for key, value in citations.items())
    return replace(report, table=rows or None, columns=columns, context=context, header=expand(template.header),
                   footer=expand(template.footer), logo=template.logo, executive=tuple(highlights),
                   chart=template.chart, links=tuple(links), money=data.get("field") == "order_amount")


def tabular(report):
    if report.table is not None:
        yield (*report.columns, report.references)
        for row, (_, sources) in zip(report.table, report.points, strict=True):
            yield row["group"], row["value"], sources
    else:
        yield report.item_heading, report.references
        yield from report.points


# A spreadsheet may skip whitespace, control and invisible characters before it looks for a formula.
INVISIBLE = r"[\s\x00-\x1f\x7f\u00ad\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
FORMULA = re.compile(rf"^(?:[\t\r\n]|{INVISIBLE}*[=+@\-＝＋＠－])")


def spreadsheet_text(value):
    """Text for a CSV cell that must never be read as a formula."""
    return "'" + value if isinstance(value, str) and FORMULA.match(value) else value


def render_csv(report):
    output = StringIO(newline="")
    writer = csv.writer(output, quoting=csv.QUOTE_ALL)
    for i, row in enumerate(tabular(report)):
        writer.writerow([value if i and report.table and j == 1 else spreadsheet_text(value)
                         for j, value in enumerate(row)])
    return output.getvalue().encode("utf-8-sig")


def render_markdown(report):
    md = markdown_text
    lines = [md(report.header), f"# {md(report.name)}", report.at, *map(md, report.context),
             *map(md, report.executive), "", f"## {report.item_heading}", ""]
    if report.table:
        for i, row in enumerate(tabular(report)):
            lines.append("| " + " | ".join(md(str(v)) for v in row) + " |")
            if not i:
                lines.append("| --- | ---: | --- |")
    else:
        lines.extend(f"- {md(text)} ({report.references}: {md(ids)})" for text, ids in report.points)
    lines.extend(f"- {md(label)} {'▰' * round(size/5)} {value}" for label, value, size in report.bars)
    lines.extend(f"- [{md(key)}]({href})" for key, href in report.links)
    lines.append(md(report.footer))
    return ("\n".join(lines).strip() + "\n").encode()


def render_html(report):
    logo = ""
    if report.logo:
        logo = '<img width="96" alt="Servio" src="data:image/png;base64,' + base64.b64encode(LOGO.read_bytes()).decode() + '">'
    summary = "".join(f"<p>{escape(text)}</p>" for text in (*report.context, *report.executive))
    bars = "".join(f"<div>{escape(label)} <meter min='0' max='100' value='{size}'></meter> {escape(value)}</div>"
                   for label, value, size in report.bars)
    rows = []
    for i, row in enumerate(tabular(report)):
        tag = "td" if i else "th"
        rows.append("<tr>" + "".join(f"<{tag}>{escape(str(v))}</{tag}>" for v in row) + "</tr>")
    links = " · ".join(f'<a href="{escape(url)}">{escape(key)}</a>' for key, url in report.links)
    return (f'<!doctype html><html lang="{report.language}"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{escape(report.name)}</title>"
            "<style>body{font:1rem/1.6 system-ui,sans-serif;max-width:55rem;margin:2rem auto;padding:0 1rem;"
            "color:#17324a;overflow-wrap:anywhere}table{border-collapse:collapse;width:100%;margin:1rem 0}"
            "th,td{padding:.6rem;text-align:left;border-bottom:1px solid #ccdce3;white-space:pre-wrap}"
            "th{background:#154763;color:white}meter{width:30%}footer,nav{margin-top:1rem}</style>"
            f"<body>{logo}<header>{escape(report.header)}</header><h1>{escape(report.name)}</h1>"
            f"<time>{report.at}</time>{summary}{bars}<table>{''.join(rows)}</table>"
            f"<nav>{links}</nav><footer>{escape(report.footer)}</footer></body></html>").encode()


def render_docx(report):
    if report.table and len(report.table) > 3000:
        raise ReportTooLarge("rows")
    document = Document()
    section = document.sections[0]
    if report.logo:
        section.header.paragraphs[0].add_run().add_picture(str(LOGO), width=Inches(.9))
    section.header.paragraphs[0].add_run(report.header)
    section.footer.paragraphs[0].text = report.footer
    document.add_heading(report.name, 0)
    document.add_paragraph(report.at)
    for text in (*report.context, *report.executive):
        document.add_paragraph(text)
    for label, value, size in report.bars:
        document.add_paragraph(f"{label}  {'▰' * round(size/5)}  {value}")
    document.add_heading(report.item_heading, 1)
    if report.table:
        table = document.add_table(rows=0, cols=3)
        table.style = "Light Shading Accent 1"
        for values in tabular(report):
            for cell, value in zip(table.add_row().cells, values):
                cell.text = str(value)
    else:
        for point, sources in report.points:
            document.add_paragraph(point, style="List Number")
            document.add_paragraph(f"{report.references}: {sources}", style="Caption")
    for key, url in report.links:
        p = document.add_paragraph()
        if url.startswith("https://"):
            link = OxmlElement("w:hyperlink")
            link.set(qn("r:id"), p.part.relate_to(url, RT.HYPERLINK, is_external=True))
            link.append(p.add_run(key)._r)
            p._p.append(link)
        else:
            p.add_run(f"{key} · {url}")
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def render_xlsx(report):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = report.item_heading
    sheet.append([report.name, report.at])
    for i, values in enumerate(tabular(report)):
        row = list(values)
        money = i and report.table and report.money
        if i and report.table and len(str(row[1]).replace(".", "").lstrip("-")) <= 15 and money:
            row[1] = Decimal(row[1])
        elif i and report.table and isinstance(row[1], float):
            row[1] = float(f"{row[1]:.15g}")
        elif i and report.table and len(str(row[1]).replace(".", "").lstrip("-")) > 15:
            row[1] = str(row[1])
        if any(isinstance(value, str) and len(value) > 32767 for value in row):
            raise ReportTooLarge("cell")
        sheet.append(row)
        if money:
            sheet.cell(sheet.max_row, 2).number_format = "#,##0.00"
    sheet.freeze_panes = "A3"
    sheet.auto_filter.ref = f"A2:{'C' if report.table else 'B'}{sheet.max_row}"
    if report.bars and not report.money:
        sheet.conditional_formatting.add(f"B3:B{sheet.max_row}", DataBarRule(
            start_type="num", start_value=0, end_type="max", color="75D3C2"))
    if report.bars:
        chart = workbook.create_sheet(report.tr("กราฟ", "Chart"))
        chart.append([report.columns[0], report.columns[1], report.tr("ขนาดเทียบค่าสูงสุดในหน่วยเดียวกัน", "Relative magnitude per unit")])
        for label, value, magnitude in report.bars:
            chart.append([label, value, magnitude])
        chart.conditional_formatting.add(f"C2:C{chart.max_row}", DataBarRule(
            start_type="num", start_value=0, end_type="num", end_value=100, color="34B6A0", showValue=False))
    if report.context:
        info = workbook.create_sheet(report.tr("ข้อมูลรายงาน", "Report"))
        if report.logo:
            logo = Image(str(LOGO))
            logo.width, logo.height = 112, 64
            info.add_image(logo, "B1")
            info.row_dimensions[1].height = 55
        for text in (report.header, report.name, *report.context, *report.executive, report.footer):
            if len(text) > 32767:
                raise ReportTooLarge("cell")
            info.append([text])
        for key, url in report.links:
            info.append([key, url])
            if url.startswith("https://"):
                info.cell(info.max_row, 2).hyperlink = url
    for tab in workbook:
        for row in tab.iter_rows():
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                    # Keeps it text when someone edits the cell or saves the sheet in another format.
                    cell.quotePrefix = bool(FORMULA.match(cell.value))
                cell.alignment = Alignment(wrap_text=True, vertical="top")
                if cell.row == 1 or (tab == sheet and cell.row == 2):
                    cell.font = Font(bold=True, color="FFFFFF")
                    cell.fill = PatternFill("solid", fgColor="154763")
        tab.column_dimensions["A"].width = 72
        tab.column_dimensions["B"].width = 38
        tab.column_dimensions["C"].width = 34
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


class ReportTooLarge(ValueError):
    def __init__(self, reason="bytes"):
        super().__init__(reason)
        self.reason = reason


def render_pdf(report):
    if len(report.header) > 300:
        raise ReportTooLarge("header")
    if len(report.footer) > 180:
        raise ReportTooLarge("footer")
    if len(report.points) > 3000:
        raise ReportTooLarge("rows")

    class PDF(FPDF):
        def header(self):
            if self.page_no() > 100:
                raise ReportTooLarge("pages")
            if report.logo:
                self.image(str(LOGO), x=12, y=7, w=23)
            self.set_font("NotoThai", size=9)
            self.set_text_color(20, 80, 93)
            self.set_x(39 if report.logo else 12)
            self.multi_cell(0, 5, report.header, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            self.set_y(max(self.y + 2, 23 if report.logo else 12))

        def footer(self):
            self.set_y(-17)
            self.set_font("NotoThai", size=8)
            self.set_text_color(60, 86, 104)
            self.multi_cell(0, 4, f"{self.page_no()}  ·  {report.footer}")

    pdf = PDF()
    pdf.set_title(report.name)
    pdf.add_font("NotoThai", fname=THAI_PDF_FONT)
    pdf.set_text_shaping(True)
    pdf.set_auto_page_break(True, margin=21)
    pdf.add_page()

    def paragraph(text, size=10, height=6, link=""):
        pdf.set_font("NotoThai", size=size)
        pdf.multi_cell(0, height, text, new_x=XPos.LMARGIN, new_y=YPos.NEXT, link=link)

    pdf.set_text_color(16, 58, 86)
    paragraph(report.name, 22, 12)
    paragraph(report.at)
    for line in report.context:
        paragraph(line)
    pdf.ln(3)
    for line in report.executive:
        paragraph(line, 14, 9)
    pdf.ln(2)
    for label, value, size in report.bars:
        if pdf.will_page_break(13):
            pdf.add_page()
        paragraph(f"{label}   {value}")
        pdf.set_fill_color(15, 139, 132)
        if size:
            pdf.rect(pdf.l_margin, pdf.y, size * 1.65, 2.5, "F")
        pdf.ln(5)
    pdf.set_text_color(22, 48, 68)
    paragraph(report.item_heading, 14, 8)
    if report.table:
        pdf.set_font("NotoThai", size=10)
        pdf.set_fill_color(255, 255, 255)
        pdf.set_draw_color(194, 211, 221)
        with pdf.table(col_widths=(42, 23, 35), line_height=8, padding=1,
                       headings_style=FontFace(color=255, fill_color=(21, 71, 99)),
                       borders_layout="HORIZONTAL_LINES", wrapmode="CHAR") as table:
            for values in tabular(report):
                table.row([str(value) for value in values])
    else:
        for index, (point, sources) in enumerate(report.points, start=1):
            paragraph(f"{index}. {point}", 11, 7)
            paragraph(f"{report.references}: {sources}", 9, 5)
            pdf.ln(3)
    pdf.ln(5)
    pdf.set_text_color(20, 80, 93)
    if report.links:
        paragraph(report.tr("ประวัติและหลักฐาน", "History and evidence"), 12, 8)
    for key, url in report.links:
        if url.startswith("https://"):
            paragraph(key if key == report.links[0][0] else f"{report.references} · {key}", 10, 6, url)
        else:
            paragraph(f"{key} · {url}", 9, 5)
    return bytes(pdf.output())


RENDERERS = {"md": render_markdown, "html": render_html, "docx": render_docx,
             "pdf": render_pdf, "xlsx": render_xlsx, "csv": render_csv}
