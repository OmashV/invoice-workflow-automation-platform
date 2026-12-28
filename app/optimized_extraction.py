import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from math import ceil, floor
from pathlib import Path
from statistics import median
from time import perf_counter

from PIL import Image, ImageOps

from app import ocr
from app.config import Settings
from app.extraction_schemas import ExtractionPayload
from app.invoice_parser import TABLE_END, labeled_fields, parse_invoice, parse_item, read_amount, table_columns
from app.text_extraction import ExtractedPage, extract_pages

CANDIDATE_VERSION = "1.1.0-candidate.1"
NET_FIELDS = ("quantity", "unit_price", "net_line_amount")
CENT = Decimal("0.01")


@dataclass(frozen=True)
class TableRow:
    index: int
    description: list[ocr.Word]
    cells: list[list[ocr.Word]]


def split_columns(words: list[ocr.Word]) -> list[list[ocr.Word]]:
    groups = [[words[0]]]
    for left, right in zip(words, words[1:]):
        if ocr.column_break(left, right):
            groups.append([])
        groups[-1].append(right)
    return groups


def numbered_description(words: list[ocr.Word], heading: list[ocr.Word]) -> str:
    description_start = next((word.left for word in heading if word.text.casefold() in {"description", "item", "items"}), None)
    first = words[0]
    if (description_start is not None and heading[0].text == "#" and len(words) > 1
            and first.left < description_start <= words[1].left
            and re.fullmatch(r"[Oo0-9]{1,4}[.)]?", first.text) and any(char.isdigit() for char in first.text)
            and any(char.isalpha() for char in words[1].text)):
        return " ".join(word.text for word in words[1:])
    return " ".join(word.text for word in words)


def net_agrees(values: dict[str, Decimal | None]) -> bool:
    quantity, price, net = (values.get(field) for field in NET_FIELDS)
    if quantity is None or price is None or net is None:
        return False
    with localcontext() as context:
        context.prec = 90
        return abs((quantity * price).quantize(CENT, rounding=ROUND_HALF_UP) - net) <= CENT


def cell_value(image: Image.Image, box: tuple[int, int, int, int], settings: Settings, deadline: float) -> str | None:
    left, top, right, bottom = box
    if right <= left or bottom <= top:
        return None
    with image.crop(box) as region:
        readings = []
        for cutoff in (135, 175):
            remaining = deadline - perf_counter()
            if remaining < 0.1:
                return None
            with region.point(lambda pixel: 0 if pixel < cutoff else 255) as mask, ImageOps.expand(mask, border=12, fill=255) as padded:
                try:
                    lines = ocr.ocr_lines(padded, settings.ocr_language, remaining, 7, numeric_only=True)
                except ocr.PageFailure:
                    return None
                if len(lines) != 1 or len(lines[0]) != 1:
                    return None
                token = lines[0][0].text
                if read_amount(token)[0] is None:
                    return None
                readings.append(token)
        return readings[0] if read_amount(readings[0])[0] == read_amount(readings[1])[0] else None


def reread_table(image: Image.Image, output: list[str], heading: list[ocr.Word], columns: tuple[str, ...],
                 rows: list[TableRow], settings: Settings, deadline: float) -> None:
    edges = [median(max(word.left + word.width for word in row.cells[index]) for row in rows)
             for index in range(len(columns))]
    if len(edges) < 2 or any(next_edge - edge < 12 for edge, next_edge in zip(edges, edges[1:])):
        return
    for row in rows:
        tokens = [" ".join(word.text for word in cell) for cell in row.cells]
        original_tokens = list(tokens)
        values = {field: read_amount(token)[0] for field, token in zip(columns, tokens, strict=True)}
        complete_net = all(values.get(field) is not None for field in NET_FIELDS)
        needs_check = complete_net and not net_agrees(values)
        cells_to_read = [index for index, field in enumerate(columns) if field != "tax_rate" and (
            values[field] is None or needs_check and field in NET_FIELDS
        )]
        recovered = {}
        row_words = [word for cell in row.cells for word in cell]
        height = median(word.height for word in row_words)
        for index in cells_to_read:
            edge = edges[index]
            spacing = edge - edges[index - 1] if index else edges[1] - edge
            cell = row.cells[index]
            center = median(word.top + word.height / 2 for word in cell)
            box = (max(0, floor(edge - spacing * 0.78)), max(0, floor(center - height * 0.75)),
                   min(image.width, ceil(edge + max(4, spacing * 0.15))), min(image.height, ceil(center + height * 0.75)))
            reading = cell_value(image, box, settings, deadline)
            if reading is not None and read_amount(reading)[0] != values[columns[index]]:
                recovered[index] = reading
        alternatives = [index for index, token in recovered.items() if values[columns[index]] is not None
                        and needs_check and net_agrees(values | {columns[index]: read_amount(token)[0]})]
        for index, token in recovered.items():
            # Arithmetic screens existing numbers. Every replacement comes from the image.
            if values[columns[index]] is None or (len(alternatives) == 1 and index == alternatives[0]):
                tokens[index] = token
        description = numbered_description(row.description, heading)
        if tokens != original_tokens or description != " ".join(word.text for word in row.description):
            output[row.index] = "   ".join([description, *tokens])


def recognize_table_cells(image: Image.Image, settings: Settings, *, dark_bands=()) -> tuple[str, list[float]]:
    deadline = perf_counter() + settings.ocr_page_timeout_seconds
    lines = ocr.recognized_lines(image, settings, dark_bands=dark_bands)
    output = [ocr.assemble_line(line) for line in lines]
    tables = []
    columns = ()
    for index, (words, text) in enumerate(zip(lines, output, strict=True)):
        if detected := table_columns(text):
            columns = detected
            tables.append((words, columns, []))
        elif labeled_fields(text) or TABLE_END.match(text):
            columns = ()
        elif columns:
            groups = split_columns(words)
            item, _ = parse_item(text, 1, columns)
            if item is not None and len(groups) > len(columns):
                description = [word for group in groups[:-len(columns)] for word in group]
                tables[-1][2].append(TableRow(index, description, groups[-len(columns):]))
    for heading, columns, rows in tables:
        if rows:
            reread_table(image, output, heading, columns, rows, settings, deadline)
    confidence = [word.confidence for line in lines for word in line if word.confidence is not None]
    return "\n".join(output), confidence


def candidate_extraction(path: Path, mime_type: str, settings: Settings) -> tuple[ExtractionPayload, list[ExtractedPage]]:
    pages = extract_pages(path, mime_type, settings, recognizer=recognize_table_cells)
    payload = parse_invoice(pages)
    payload.parser_version = CANDIDATE_VERSION
    return payload, pages
