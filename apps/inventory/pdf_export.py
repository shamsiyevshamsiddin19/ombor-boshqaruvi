"""Clean, tabular PDF exports (reportlab). Shared by expenses and the monthly ledger.

DejaVu Sans is vendored in apps/inventory/fonts/ — it covers Cyrillic + the Uzbek Latin
apostrophe, which reportlab's built-in Helvetica cannot render, regardless of the OS.
"""

from __future__ import annotations

import os
from datetime import date

from django.http import HttpResponse
from django.utils import timezone
from django.utils.html import escape
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

_FONTS_DIR = os.path.join(os.path.dirname(__file__), "fonts")
_FONT_REGULAR = "DejaVuSans"
_FONT_BOLD = "DejaVuSans-Bold"
_fonts_registered = False


def _register_fonts() -> None:
    global _fonts_registered
    if _fonts_registered:
        return
    pdfmetrics.registerFont(TTFont(_FONT_REGULAR, os.path.join(_FONTS_DIR, "DejaVuSans.ttf")))
    pdfmetrics.registerFont(TTFont(_FONT_BOLD, os.path.join(_FONTS_DIR, "DejaVuSans-Bold.ttf")))
    _fonts_registered = True


_INK = colors.HexColor("#09090b")
_MUTED = colors.HexColor("#71717a")
_LINE = colors.HexColor("#e4e4e7")
_ZEBRA = colors.HexColor("#f4f4f5")
_TOTAL_BG = colors.HexColor("#f4f4f5")


def render_pdf_table(
    *,
    title: str,
    period_label: str,
    headers: list[str],
    rows: list[list[str]],
    col_widths: list[float],
    right_align_cols: set[int] = frozenset(),
    totals_row: list[str] | None = None,
) -> bytes:
    """A4 landscape, header band, zebra-striped rows, optional bold totals row at the bottom.

    ``col_widths`` are relative weights: the table always spans the full printable width,
    so every column (the last one included) has room, and long text wraps inside its cell
    instead of running past the table edge.
    """
    _register_fonts()
    import io

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=14 * mm,
        bottomMargin=16 * mm,
        title=title,
    )

    # ParagraphStyle's default leading (12pt) is shorter than our font sizes unless set
    # explicitly, which makes stacked paragraphs overlap instead of stacking cleanly.
    title_style = ParagraphStyle("title", fontName=_FONT_BOLD, fontSize=16, leading=20, textColor=_INK, spaceAfter=4)
    subtitle_style = ParagraphStyle("subtitle", fontName=_FONT_REGULAR, fontSize=10, leading=14, textColor=_MUTED)

    def cell_style(name: str, *, bold: bool = False, right: bool = False, color=_INK) -> ParagraphStyle:
        return ParagraphStyle(
            name,
            fontName=_FONT_BOLD if bold else _FONT_REGULAR,
            fontSize=9,
            leading=12,
            textColor=color,
            alignment=TA_RIGHT if right else TA_LEFT,
        )

    body = {False: cell_style("body"), True: cell_style("body-r", right=True)}
    head = {
        False: cell_style("head", bold=True, color=colors.white),
        True: cell_style("head-r", bold=True, right=True, color=colors.white),
    }
    total = {False: cell_style("total", bold=True), True: cell_style("total-r", bold=True, right=True)}

    def as_row(values: list, styles: dict) -> list:
        # Paragraphs wrap long names and notes within their column; text is escaped for reportlab markup.
        return [Paragraph(escape(str(value if value is not None else "")), styles[i in right_align_cols])
                for i, value in enumerate(values)]

    story = [
        Paragraph(escape(title), title_style),
        Paragraph(escape(period_label), subtitle_style),
        Spacer(1, 10),
    ]

    table_data = [as_row(headers, head)] + [as_row(row, body) for row in rows]
    if not rows:
        empty = Paragraph(escape(_EMPTY_TEXT), cell_style("empty", color=_MUTED))
        table_data.append([empty] + [""] * (len(headers) - 1))
    if totals_row:
        table_data.append(as_row(totals_row, total))

    weight = sum(col_widths) or 1
    widths = [doc.width * w / weight for w in col_widths]
    table = Table(table_data, colWidths=widths, repeatRows=1, hAlign="LEFT")

    last = len(table_data) - 1
    body_end = last - 1 if totals_row else last
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), _INK),
        ("ROWBACKGROUNDS", (0, 1), (-1, body_end), [colors.white, _ZEBRA]),
        ("LINEBELOW", (0, 1), (-1, body_end), 0.5, _LINE),
        # Horizontal rules only: a full box would be left open at every page break.
        ("LINEBELOW", (0, -1), (-1, -1), 0.75, _INK),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]
    if not rows:
        style.append(("SPAN", (0, 1), (-1, 1)))
    if totals_row:
        style += [
            ("BACKGROUND", (0, last), (-1, last), _TOTAL_BG),
            ("LINEABOVE", (0, last), (-1, last), 1, _INK),
        ]
    table.setStyle(TableStyle(style))
    story.append(table)

    page_width = landscape(A4)[0]

    def _footer(canvas, _doc) -> None:
        canvas.saveState()
        canvas.setStrokeColor(_LINE)
        canvas.setLineWidth(0.5)
        canvas.line(14 * mm, 11 * mm, page_width - 14 * mm, 11 * mm)
        canvas.setFont(_FONT_REGULAR, 8)
        canvas.setFillColor(_MUTED)
        stamp = timezone.localtime().strftime("%Y-%m-%d %H:%M")
        canvas.drawString(14 * mm, 7 * mm, f"{title} · Yaratildi: {stamp}")
        canvas.drawRightString(page_width - 14 * mm, 7 * mm, f"{canvas.getPageNumber()}-bet")
        canvas.restoreState()

    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buffer.getvalue()


#: Shown in place of rows when the chosen period has none.
_EMPTY_TEXT = "Tanlangan davrda yozuv yo'q."


def pdf_response(pdf_bytes: bytes, filename: str) -> HttpResponse:
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def format_period_label(start: date | None, end: date | None, *, fallback: str) -> str:
    if start and end:
        return f"{start:%Y-%m-%d} — {end:%Y-%m-%d}"
    if start:
        return f"{start:%Y-%m-%d} dan"
    if end:
        return f"{end:%Y-%m-%d} gacha"
    return fallback
