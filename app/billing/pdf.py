from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.money import money


def _inr(value) -> str:
    return f"INR {money(value):,.2f}"


def render_invoice_pdf(invoice: dict, items: list[dict], client_name: str, client_email: str | None,
                       therapist_name: str | None, business_name: str) -> bytes:
    """A plain, printable invoice. Every value comes from the stored invoice, so a re-download is identical."""
    styles = getSampleStyleSheet()
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=16 * mm,
                            title=f"Invoice {invoice['invoice_number']}", author=business_name)
    e = lambda v: escape(str(v)) if v is not None else ""  # noqa: E731  (reportlab paragraphs parse markup)
    story = [
        Paragraph(e(business_name), styles["Title"]),
        Paragraph(f"<b>Invoice {e(invoice['invoice_number'])}</b>", styles["Heading2"]),
        Paragraph(f"Date: {e(invoice['invoice_date'])} &nbsp;&nbsp; Due: {e(invoice.get('due_date') or 'on receipt')} "
                  f"&nbsp;&nbsp; Status: {e(invoice['status'].replace('_', ' ').title())}", styles["Normal"]),
        Spacer(1, 6 * mm),
        Paragraph(f"<b>Billed to</b><br/>{e(client_name)}" + (f"<br/>{e(client_email)}" if client_email else ""), styles["Normal"]),
    ]
    if therapist_name:
        story.append(Spacer(1, 3 * mm))
        story.append(Paragraph(f"<b>Provider</b><br/>{e(therapist_name)}", styles["Normal"]))
    story.append(Spacer(1, 6 * mm))

    rows = [["Description", "Qty", "Unit price", "Tax", "Amount"]]
    for i in items:
        rows.append([Paragraph(e(i["description"]), styles["Normal"]), str(i["quantity"]), _inr(i["unit_price"]),
                     f"{Decimal(str(i['tax_rate'])):.2f}%", _inr(Decimal(str(i["line_total"])) + Decimal(str(i["tax_amount"])))])
    table = Table(rows, colWidths=[78 * mm, 14 * mm, 32 * mm, 18 * mm, 32 * mm], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("ALIGN", (1, 0), (-1, -1), "RIGHT"), ("GRID", (0, 0), (-1, -1), 0.25, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    story += [table, Spacer(1, 5 * mm)]

    totals = [["Subtotal", _inr(invoice["subtotal"])], ["Tax", _inr(invoice["tax_amount"])]]
    if Decimal(str(invoice["discount_amount"])) > 0:
        totals.append(["Discount", "- " + _inr(invoice["discount_amount"])])
    totals += [["Total", _inr(invoice["total_amount"])], ["Paid", _inr(invoice["amount_paid"])], ["Balance due", _inr(invoice["balance_due"])]]
    t2 = Table(totals, colWidths=[40 * mm, 40 * mm], hAlign="RIGHT")
    t2.setStyle(TableStyle([("ALIGN", (1, 0), (1, -1), "RIGHT"), ("FONTNAME", (0, 3), (-1, 3), "Helvetica-Bold"),
                            ("FONTNAME", (0, 5), (-1, 5), "Helvetica-Bold"), ("LINEABOVE", (0, 3), (-1, 3), 0.5, colors.black)]))
    story.append(t2)
    if invoice.get("notes"):
        story += [Spacer(1, 6 * mm), Paragraph(f"<b>Notes</b><br/>{e(invoice['notes'])}", styles["Normal"])]
    doc.build(story)
    return buf.getvalue()
