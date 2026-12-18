from decimal import Decimal
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.money import money

LOGO = Path(__file__).parent / "assets" / "selves-and-spaces-logo.png"
LOGO_RATIO = 575 / 605  # height / width of the cropped logo

PLUM = colors.HexColor("#3B1F4F")
BRAND = colors.HexColor("#6B3FA0")
LILAC = colors.HexColor("#EFE4F8")
LILAC_LINE = colors.HexColor("#D5C3EA")
MIST = colors.HexColor("#FAF7FD")
MUTED = colors.HexColor("#5E4A73")
INK = colors.HexColor("#231430")
STATUS_COLOURS = {"paid": "#4A7C59", "waived": "#4A7C59", "issued": "#B7791F", "partially_paid": "#B7791F",
                  "overdue": "#B83232", "cancelled": "#B83232", "draft": "#6B7280"}

W = A4[0] - 36 * mm  # usable width


def _inr(value) -> str:
    return f"INR {money(value):,.2f}"


def _style(name, **kw) -> ParagraphStyle:
    return ParagraphStyle(name, fontName=kw.pop("fontName", "Helvetica"), fontSize=kw.pop("fontSize", 9.5),
                          leading=kw.pop("leading", 13), textColor=kw.pop("textColor", INK), **kw)


BODY = _style("body")
SMALL = _style("small", fontSize=8.5, leading=11, textColor=MUTED)
LABEL = _style("label", fontName="Helvetica-Bold", fontSize=8, leading=10, textColor=BRAND)
RIGHT = _style("right", alignment=TA_RIGHT)
TITLE = _style("title", fontName="Helvetica-Bold", fontSize=26, leading=30, textColor=PLUM, alignment=TA_RIGHT)
TH = _style("th", fontName="Helvetica-Bold", fontSize=9, textColor=colors.white)
TH_R = _style("thr", fontName="Helvetica-Bold", fontSize=9, textColor=colors.white, alignment=TA_RIGHT)


def render_invoice_pdf(invoice: dict, items: list[dict], client_name: str, client_email: str | None,
                       therapist_name: str | None, business_name: str) -> bytes:
    """A branded, printable invoice. Every value comes from the stored invoice, so a re-download is identical."""
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=14 * mm, bottomMargin=24 * mm,
                            title=f"Invoice {invoice['invoice_number']}", author=business_name, invariant=True)
    e = lambda v: escape(str(v)) if v is not None else ""  # noqa: E731  (reportlab paragraphs parse markup)

    status = invoice.get("display_status") or invoice["status"]
    pill = _style("pill", fontName="Helvetica-Bold", fontSize=8.5, leading=11, textColor=colors.white, alignment=1)
    pill_cell = Table([[Paragraph(e(status.replace("_", " ").upper()), pill)]], colWidths=[30 * mm])
    pill_cell.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(STATUS_COLOURS.get(status, "#6B7280"))),
                                   ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                                   ("ROUNDEDCORNERS", [8, 8, 8, 8])]))
    logo_w = 52 * mm
    meta = [
        [Paragraph("INVOICE", TITLE)],
        [Paragraph(f"<b>{e(invoice['invoice_number'])}</b>", RIGHT)],
        [Paragraph(f"Date: {e(invoice['invoice_date'])}", RIGHT)],
        [Paragraph(f"Due: {e(invoice.get('due_date') or 'on receipt')}", RIGHT)],
        [pill_cell],
    ]
    meta_t = Table(meta, colWidths=[W - logo_w - 6 * mm], hAlign="RIGHT")
    meta_t.setStyle(TableStyle([("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
                                ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                                ("ALIGN", (0, 4), (0, 4), "RIGHT"), ("TOPPADDING", (0, 4), (0, 4), 5)]))
    head = Table([[Image(str(LOGO), width=logo_w, height=logo_w * LOGO_RATIO), meta_t]], colWidths=[logo_w + 6 * mm, W - logo_w - 6 * mm])
    head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                              ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("LINEBELOW", (0, 0), (-1, 0), 1.5, BRAND),
                              ("BOTTOMPADDING", (0, 0), (-1, 0), 8)]))

    billed = [Paragraph("BILLED TO", LABEL), Paragraph(f"<b>{e(client_name)}</b>", BODY)]
    if client_email:
        billed.append(Paragraph(e(client_email), SMALL))
    provider = [Paragraph("PROVIDER", LABEL), Paragraph(f"<b>{e(therapist_name)}</b>" if therapist_name else e(business_name), BODY)]
    if therapist_name:
        provider.append(Paragraph(e(business_name), SMALL))
    parties = Table([[billed, provider]], colWidths=[W / 2, W / 2])
    parties.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), LILAC), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                                 ("LEFTPADDING", (0, 0), (-1, -1), 10), ("TOPPADDING", (0, 0), (-1, -1), 8),
                                 ("BOTTOMPADDING", (0, 0), (-1, -1), 8), ("ROUNDEDCORNERS", [6, 6, 6, 6])]))

    rows = [[Paragraph("Description", TH), Paragraph("Qty", TH_R), Paragraph("Unit price", TH_R), Paragraph("Tax", TH_R),
             Paragraph("Amount", TH_R)]]
    for i in items:
        rows.append([Paragraph(e(i["description"]), BODY), Paragraph(e(i["quantity"]), RIGHT), Paragraph(_inr(i["unit_price"]), RIGHT),
                     Paragraph(f"{Decimal(str(i['tax_rate'])):.2f}%", RIGHT),
                     Paragraph(_inr(Decimal(str(i["line_total"])) + Decimal(str(i["tax_amount"]))), RIGHT)])
    table = Table(rows, colWidths=[W - 14 * mm - 32 * mm - 18 * mm - 32 * mm, 14 * mm, 32 * mm, 18 * mm, 32 * mm], repeatRows=1)
    style = [("BACKGROUND", (0, 0), (-1, 0), BRAND), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
             ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
             ("LINEBELOW", (0, 1), (-1, -1), 0.4, LILAC_LINE)]
    style += [("BACKGROUND", (0, r), (-1, r), MIST) for r in range(2, len(rows), 2)]
    table.setStyle(TableStyle(style))

    totals = [["Subtotal", _inr(invoice["subtotal"])], ["Tax", _inr(invoice["tax_amount"])]]
    if Decimal(str(invoice["discount_amount"])) > 0:
        totals.append(["Discount", "- " + _inr(invoice["discount_amount"])])
    totals += [["Total", _inr(invoice["total_amount"])], ["Paid", _inr(invoice["amount_paid"])]]
    last = len(totals)
    totals.append(["Balance due", _inr(invoice["balance_due"])])
    t2 = Table(totals, colWidths=[42 * mm, 46 * mm], hAlign="RIGHT")
    t2.setStyle(TableStyle([
        ("ALIGN", (1, 0), (1, -1), "RIGHT"), ("TEXTCOLOR", (0, 0), (-1, -1), MUTED), ("FONTSIZE", (0, 0), (-1, -1), 9.5),
        ("FONTNAME", (0, last - 2), (-1, last - 2), "Helvetica-Bold"), ("TEXTCOLOR", (0, last - 2), (-1, last - 2), PLUM),
        ("LINEABOVE", (0, last - 2), (-1, last - 2), 0.6, LILAC_LINE),
        ("BACKGROUND", (0, last), (-1, last), PLUM), ("TEXTCOLOR", (0, last), (-1, last), colors.white),
        ("FONTNAME", (0, last), (-1, last), "Helvetica-Bold"), ("FONTSIZE", (0, last), (-1, last), 11.5),
        ("TOPPADDING", (0, last), (-1, last), 7), ("BOTTOMPADDING", (0, last), (-1, last), 7),
        ("LEFTPADDING", (0, last), (0, last), 10), ("RIGHTPADDING", (-1, last), (-1, last), 10),
    ]))

    story = [head, Spacer(1, 7 * mm), parties, Spacer(1, 7 * mm), table, KeepTogether([Spacer(1, 6 * mm), t2])]
    if invoice.get("notes"):
        story += [Spacer(1, 8 * mm), Paragraph("NOTES", LABEL), Spacer(1, 2), Paragraph(e(invoice["notes"]), BODY)]

    def footer(canvas, d):
        canvas.saveState()
        canvas.setStrokeColor(LILAC_LINE)
        canvas.line(18 * mm, 17 * mm, A4[0] - 18 * mm, 17 * mm)
        canvas.setFont("Helvetica", 8.5)
        canvas.setFillColor(MUTED)
        canvas.drawString(18 * mm, 12 * mm, f"Thank you for choosing {business_name}  |  Towards integrated wellness")
        canvas.drawRightString(A4[0] - 18 * mm, 12 * mm, f"Page {d.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()
