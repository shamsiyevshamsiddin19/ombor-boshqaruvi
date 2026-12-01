"""Clean, tabular PDF exports (reportlab). Shared by expenses and the monthly ledger.

DejaVu Sans is vendored in apps/inventory/fonts/ — it covers Cyrillic + the Uzbek Latin
apostrophe, which reportlab's built-in Helvetica cannot render, regardless of the OS.
"""

from __future__ import annotations

import os
from datetime import date

from django.http import HttpResponse
from django.utils import timezone
from reportlab.lib import colors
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
_ZEBRA = colors.HexColor("#ececee")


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
    """A4 landscape, header band, zebra-striped rows, optional bold totals row at the bottom."""
    _register_fonts()
    import io

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title=title,
    )

    # ParagraphStyle's default leading (12pt) is shorter than our font sizes unless set
    # explicitly, which makes stacked paragraphs overlap instead of stacking cleanly.
    title_style = ParagraphStyle("title", fontName=_FONT_BOLD, fontSize=16, leading=20, textColor=_INK, spaceAfter=4)
    subtitle_style = ParagraphStyle("subtitle", fontName=_FONT_REGULAR, fontSize=10, leading=14, textColor=_MUTED)

    story = [
        Paragraph(title, title_style),
        Paragraph(period_label, subtitle_style),
        Spacer(1, 10),
    ]

    table_data = [headers] + rows
    if totals_row:
        table_data.append(totals_row)

    table = Table(table_data, colWidths=col_widths, repeatRows=1)
    style = [
        ("FONTNAME", (0, 0), (-1, -1), _FONT_REGULAR),
        ("FONTNAME", (0, 0), (-1, 0), _FONT_BOLD),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("TEXTCOLOR", (0, 0), (-1, -1), _INK),
        ("BACKGROUND", (0, 0), (-1, 0), _INK),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("ROWBACKGROUNDS", (0, 1), (-1, len(table_data) - (2 if totals_row else 1)), [colors.white, _ZEBRA]),
        ("LINEBELOW", (0, 0), (-1, 0), 0.75, _INK),
        ("LINEBELOW", (0, 1), (-1, -1), 0.5, _LINE),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]
    for col in right_align_cols:
        style.append(("ALIGN", (col, 0), (col, -1), "RIGHT"))
    if totals_row:
        last = len(table_data) - 1
        style += [
            ("FONTNAME", (0, last), (-1, last), _FONT_BOLD),
            ("LINEABOVE", (0, last), (-1, last), 0.75, _INK),
            ("BACKGROUND", (0, last), (-1, last), colors.white),
        ]
    table.setStyle(TableStyle(style))
    story.append(table)

    def _footer(canvas, _doc) -> None:
        canvas.saveState()
        canvas.setFont(_FONT_REGULAR, 8)
        canvas.setFillColor(_MUTED)
        stamp = timezone.localtime().strftime("%Y-%m-%d %H:%M")
        canvas.drawString(14 * mm, 8 * mm, f"Yaratildi: {stamp}")
        canvas.drawRightString(landscape(A4)[0] - 14 * mm, 8 * mm, f"{canvas.getPageNumber()}-bet")
        canvas.restoreState()

    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buffer.getvalue()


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
