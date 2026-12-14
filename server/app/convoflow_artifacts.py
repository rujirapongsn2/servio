"""Stored ConvoFlow report files and format renderers."""
from dataclasses import dataclass
from datetime import datetime
from html import escape
from io import BytesIO
from pathlib import Path
import re
from typing import Literal

from docx import Document
from fpdf import FPDF
from fpdf.enums import XPos, YPos
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from sqlalchemy import ForeignKey, LargeBinary, String
from sqlalchemy.orm import Mapped, mapped_column

from app.orm_models import Base

ArtifactFormat = Literal["md", "docx", "pdf", "html", "xlsx"]
MIME_TYPES = {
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


@dataclass(frozen=True)
class Report:
    name: str
    at: str
    language: str
    points: tuple[tuple[str, str], ...]
    table: list[dict] | None = None
    columns: tuple[str, str] | None = None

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


def render_markdown(report: Report) -> bytes:
    lines = [f"# {markdown_text(report.name)}", "", report.at, "", f"## {report.item_heading}", ""]
    lines.extend(f"- {markdown_text(point)} ({report.references}: {sources})" for point, sources in report.points)
    return ("\n".join(lines) + "\n").encode("utf-8")


def render_html(report: Report) -> bytes:
    points = "".join(f"<li><p>{escape(point)}</p><small>{report.references}: {sources}</small></li>"
                     for point, sources in report.points)
    return (f'<!doctype html><html lang="{report.language}"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{escape(report.name)}</title>"
            "<style>body{font:1rem/1.6 system-ui,sans-serif;max-width:50rem;margin:3rem auto;padding:0 1.5rem}"
            "p{white-space:pre-wrap;overflow-wrap:anywhere}li{margin-bottom:1rem}small,time{color:#4b5563}</style>"
            f"</head><body><h1>{escape(report.name)}</h1><time>{report.at}</time>"
            f"<h2>{report.item_heading}</h2><ol>{points}</ol></body></html>").encode("utf-8")


def render_docx(report: Report) -> bytes:
    document = Document()
    document.add_heading(report.name, 0)
    document.add_paragraph(report.at)
    document.add_heading(report.item_heading, 1)
    for point, sources in report.points:
        document.add_paragraph(point, style="List Number")
        document.add_paragraph(f"{report.references}: {sources}", style="Caption")
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def render_xlsx(report: Report) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = report.item_heading
    sheet.append([report.name, report.at])
    if report.table is not None:
        sheet.append(report.columns)
        for row in report.table:
            value = row["value"]
            money = isinstance(value, str) and report.columns[1] == "sum(order_amount)"
            if money and len(value.replace(".", "").lstrip("-")) <= 15:
                from decimal import Decimal
                value = Decimal(value)
            sheet.append([row["group"], value])
            if money:
                sheet.cell(sheet.max_row, 2).number_format = "#,##0.00"
    else:
        sheet.append([report.item_heading, report.references])
        for point, sources in report.points:
            sheet.append([point, sources])
    for row in sheet.iter_rows():
        for cell in row:
            # Treat text such as =HYPERLINK(...) as a literal string in Excel.
            if isinstance(cell.value, str):
                cell.data_type = "s"
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if cell.row <= 2:
                cell.font = Font(bold=True)
    sheet.column_dimensions["A"].width = 80
    sheet.column_dimensions["B"].width = 31
    sheet.freeze_panes = "A3"
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def render_pdf(report: Report) -> bytes:
    pdf = FPDF()
    pdf.set_title(report.name)
    pdf.add_font("NotoThai", fname=THAI_PDF_FONT)
    pdf.set_text_shaping(True)
    pdf.set_auto_page_break(True, margin=18)
    pdf.add_page()

    def paragraph(text: str, size: int, height: float):
        pdf.set_font("NotoThai", size=size)
        pdf.multi_cell(0, height, text, new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    paragraph(report.name, 20, 10)
    paragraph(report.at, 10, 6)
    pdf.ln(4)
    paragraph(report.item_heading, 14, 8)
    for index, (point, sources) in enumerate(report.points, start=1):
        paragraph(f"{index}. {point}", 11, 7)
        paragraph(f"{report.references}: {sources}", 9, 5)
        pdf.ln(3)
    return bytes(pdf.output())


RENDERERS = {"md": render_markdown, "html": render_html, "docx": render_docx,
             "pdf": render_pdf, "xlsx": render_xlsx}
