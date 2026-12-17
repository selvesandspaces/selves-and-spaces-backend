from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

FOOD = {"before_food": "Before food", "after_food": "After food", "with_food": "With food"}


def render_prescription_pdf(prescription: dict, items: list[dict], client_name: str, prescriber_name: str | None,
                            business_name: str) -> bytes:
    """A plain, printable prescription built only from the stored rows, so a re-download is identical."""
    styles = getSampleStyleSheet()
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=16 * mm,
                            title="Prescription", author=business_name)
    e = lambda v: escape(str(v)) if v is not None else ""  # noqa: E731  (reportlab paragraphs parse markup)
    normal = styles["Normal"]
    date = str(prescription.get("created_at") or "")[:10]
    story = [
        Paragraph(e(business_name), styles["Title"]),
        Paragraph("<b>Prescription</b>", styles["Heading2"]),
        Paragraph(f"Date: {e(date)}", normal),
        Spacer(1, 5 * mm),
        Paragraph(f"<b>Patient</b><br/>{e(client_name)}", normal),
    ]
    if prescriber_name:
        story += [Spacer(1, 3 * mm), Paragraph(f"<b>Prescribed by</b><br/>{e(prescriber_name)}", normal)]
    story.append(Spacer(1, 6 * mm))

    rows = [["#", "Medicine", "When", "Days", "Food"]]
    for n, i in enumerate(sorted(items, key=lambda x: x.get("position", 0)), start=1):
        name = f"<b>{e(i['medicine_name'])}</b>" + (f" {e(i['dosage'])}" if i.get("dosage") else "")
        if i.get("instructions"):
            name += f"<br/><i>{e(i['instructions'])}</i>"
        rows.append([str(n), Paragraph(name, normal), i["frequency"], str(i["duration_days"]), FOOD.get(i.get("food_timing"), "")])
    table = Table(rows, colWidths=[10 * mm, 80 * mm, 26 * mm, 16 * mm, 42 * mm], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    story += [table, Spacer(1, 4 * mm), Paragraph("Timing is morning-noon-evening-night, e.g. 1-0-0-1 = morning and night.", normal)]
    if prescription.get("notes"):
        story += [Spacer(1, 6 * mm), Paragraph(f"<b>Notes</b><br/>{e(prescription['notes'])}", normal)]
    doc.build(story)
    return buf.getvalue()
