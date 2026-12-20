from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from io import BytesIO

from PIL.Image import Image
from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

DEMO_LABEL = "SYNTHETIC DEMONSTRATION INVOICE"
LINES_PER_PAGE = 15
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


@dataclass(frozen=True)
class Layout:
    color: str
    font: str
    variant: str
    date_style: str
    grouped_amounts: bool


LAYOUTS = {
    "classic": Layout("#183649", "Helvetica", "banner", "iso", True),
    "ledger": Layout("#63342F", "Courier", "rules", "slash", False),
    "studio": Layout("#375541", "Times-Roman", "side", "words", True),
    "dispatch": Layout("#433565", "Helvetica", "right", "dotted", False),
}


def display_date(value: str, layout: Layout) -> str:
    day = date.fromisoformat(value)
    formats = {
        "iso": value,
        "slash": f"{day.day:02d}/{day.month:02d}/{day.year}",
        "words": f"{day.day:02d} {MONTHS[day.month - 1]} {day.year}",
        "dotted": f"{day.day:02d}.{day.month:02d}.{day.year}",
    }
    return formats[layout.date_style]


def display_amount(value: str, layout: Layout) -> str:
    return format(Decimal(value), ",.2f" if layout.grouped_amounts else ".2f")


def invoice_details(fields: dict, layout: Layout) -> list[str]:
    number = fields["invoice_number"] or ""
    return [
        f"Invoice number: {number}".rstrip(),
        f"Invoice date: {display_date(fields['invoice_date'], layout)}",
        f"Due date: {display_date(fields['due_date'], layout)}",
        f"Currency: {fields['currency']}",
    ]


def total_rows(fields: dict, layout: Layout) -> list[str]:
    return [
        f"Subtotal: LKR {display_amount(fields['subtotal'], layout)}",
        f"Tax (fictional {Decimal(fields['tax_rate']) * 100:g}%): LKR {display_amount(fields['tax_amount'], layout)}",
        f"Total: LKR {display_amount(fields['total_amount'], layout)}",
    ]


def new_pdf(buffer: BytesIO) -> Canvas:
    pdf = Canvas(buffer, pagesize=A4, invariant=1, pageCompression=1)
    pdf.setTitle("Synthetic Demonstration Invoice")
    pdf.setAuthor("Invoice Workflow Demo")
    pdf.setSubject("Fictional data for software testing")
    return pdf


def draw_header(pdf: Canvas, fields: dict, layout: Layout) -> None:
    width, height = A4
    pdf.setFillColor(HexColor(layout.color))
    pdf.setStrokeColor(HexColor(layout.color))
    pdf.setFont(layout.font, 11)
    if layout.variant == "banner":
        pdf.rect(0, height - 96, width, 96, stroke=0, fill=1)
        pdf.setFillColor(white)
    elif layout.variant == "side":
        pdf.rect(24, height - 184, 6, 144, stroke=0, fill=1)
    else:
        pdf.line(46, height - 92, width - 46, height - 92)

    label_x = width - 46 if layout.variant == "right" else 46
    label_draw = pdf.drawRightString if layout.variant == "right" else pdf.drawString
    label_draw(label_x, height - 52, DEMO_LABEL)
    pdf.setFont(layout.font, 20)
    label_draw(label_x, height - 79, fields["extracted_vendor_name"])

    pdf.setFillColor(HexColor("#222831"))
    pdf.setFont(layout.font, 11)
    for index, detail in enumerate(invoice_details(fields, layout)):
        if layout.variant in {"banner", "side"}:
            column, row = divmod(index, 2)
            pdf.drawString(46 + column * 242, height - 124 - row * 19, detail)
        else:
            label_draw(label_x, height - 116 - index * 17, detail)


def draw_items(pdf: Canvas, items: list[dict], layout: Layout) -> float:
    width, height = A4
    y = height - 218
    pdf.setFillColor(HexColor(layout.color))
    pdf.rect(40, y - 8, width - 80, 23, stroke=0, fill=1)
    pdf.setFillColor(white)
    pdf.setFont(layout.font, 10)
    pdf.drawString(48, y, "#   Description")
    value_columns = [(314, "Qty"), (386, "Unit LKR"), (463, "Net LKR"), (545, "Tax LKR")]
    for x, title in value_columns:
        pdf.drawRightString(x, y, title)

    for index, item in enumerate(items):
        y -= 22
        if layout.variant == "rules":
            pdf.line(42, y - 6, width - 42, y - 6)
        elif index % 2 == 0:
            pdf.setFillColor(HexColor("#F0F2F4"))
            pdf.rect(40, y - 7, width - 80, 21, stroke=0, fill=1)
        pdf.setFillColor(HexColor("#222831"))
        pdf.drawString(48, y, f"{item['line_number']:02d}  {item['description']}")
        values = [item["quantity"], *(display_amount(item[key], layout) for key in (
            "unit_price", "net_line_amount", "line_tax_amount",
        ))]
        for (x, _), value in zip(value_columns, values, strict=True):
            pdf.drawRightString(x, y, value)
    return y


def render_digital(record: dict) -> bytes:
    fields = record["expected_invoice_fields"]
    layout = LAYOUTS[record["template_id"]]
    items = record["expected_line_items"]
    pages = [items[start:start + LINES_PER_PAGE] for start in range(0, len(items), LINES_PER_PAGE)]
    output = BytesIO()
    pdf = new_pdf(output)

    for number, page_items in enumerate(pages, start=1):
        draw_header(pdf, fields, layout)
        y = draw_items(pdf, page_items, layout)
        pdf.setFont(layout.font, 11)
        if number == len(pages):
            for offset, line in enumerate(total_rows(fields, layout), start=1):
                pdf.drawRightString(A4[0] - 50, y - 13 - offset * 19, line)
        pdf.setFont(layout.font, 9)
        pdf.drawString(46, 38, "All supplier and transaction details are fictional.")
        pdf.drawRightString(A4[0] - 46, 38, f"Page {number} of {len(pages)}")
        pdf.showPage()
    pdf.save()
    return output.getvalue()


def embed_scan(images: list[Image]) -> bytes:
    output = BytesIO()
    pdf = new_pdf(output)
    for image in images:
        pdf.drawImage(ImageReader(image), 0, 0, width=A4[0], height=A4[1])
        pdf.showPage()
    pdf.save()
    return output.getvalue()
