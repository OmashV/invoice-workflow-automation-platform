from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import groupby
from math import isfinite, sqrt
from pathlib import Path
from time import perf_counter

import pytesseract
from PIL import Image, ImageOps

from app.config import Settings
from app.extraction_schemas import Confidence


class PageFailure(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Word:
    text: str
    left: int
    top: int
    width: int
    height: int
    confidence: float | None


@dataclass(frozen=True)
class PreparedImage:
    pixels: Image.Image
    dark_bands: list[tuple[int, int, int, int]]


def bounded_scale(width: float, height: float, target: float, settings: Settings) -> float:
    if min(width, height) <= 0 or not (isfinite(width) and isfinite(height)):
        raise PageFailure("INVALID_PAGE_DIMENSIONS")
    return min(
        target, (settings.ocr_max_image_side - 1) / max(width, height),
        sqrt(settings.ocr_max_image_pixels / ((width + 1) * (height + 1))),
    )


def preprocess(image: Image.Image, settings: Settings, *, upscale: bool) -> PreparedImage:
    oriented = ImageOps.exif_transpose(image)
    gray = ImageOps.grayscale(oriented)
    scale = bounded_scale(*gray.size, 2 if upscale else 1, settings)
    if scale != 1:
        size = tuple(max(1, int(dimension * scale)) for dimension in gray.size)
        gray = gray.resize(size, Image.Resampling.LANCZOS)
    gray = ImageOps.autocontrast(gray, cutoff=0.2)
    return PreparedImage(gray, normalize_dark_bands(gray))


def normalize_dark_bands(image: Image.Image) -> list[tuple[int, int, int, int]]:
    """Convert wide, dark-backed headings to dark text on a light background."""
    sample = image.copy()
    sample.thumbnail((320, 450), Image.Resampling.BOX)
    pixels = sample.load()
    x_scale, y_scale = image.width / sample.width, image.height / sample.height
    candidates = []
    boxes = []
    for y in range(sample.height):
        dark = [x for x in range(sample.width) if pixels[x, y] < 115]
        if len(dark) >= sample.width * 0.55:
            candidates.append((y, dark[0], dark[-1] + 1))
    for _, band in groupby(enumerate(candidates), key=lambda item: item[1][0] - item[0]):
        rows = [row for _, row in band]
        if len(rows) < 3:
            continue
        boxes.append((round(min(row[1] for row in rows) * x_scale), round(rows[0][0] * y_scale),
                      round(max(row[2] for row in rows) * x_scale), round((rows[-1][0] + 1) * y_scale)))
        for y, left, right in rows:
            box = (round(left * x_scale), round(y * y_scale), round(right * x_scale), round((y + 1) * y_scale))
            image.paste(ImageOps.invert(image.crop(box)), box)
    return boxes


def load_original_image(path: Path, settings: Settings) -> PreparedImage:
    with Image.open(path, formats=["PNG", "JPEG"]) as image:
        if image.width * image.height > settings.document_max_image_pixels:
            raise PageFailure("IMAGE_PIXEL_LIMIT")
        if getattr(image, "n_frames", 1) != 1:
            raise PageFailure("MULTIFRAME_IMAGE")
        return preprocess(image, settings, upscale=True)


def confidence_summary(values: list[float]) -> Confidence | None:
    if not values:
        return None
    return Confidence(word_count=len(values), mean=sum(values) / len(values), minimum=min(values), maximum=max(values))


def assemble_line(words: list[Word]) -> str:
    words.sort(key=lambda word: word.left)
    parts = [words[0].text]
    for previous, current in zip(words, words[1:]):
        parts.append("   " if column_break(previous, current) else " ")
        parts.append(current.text)
    return "".join(parts)


def column_break(previous: Word, current: Word) -> bool:
    gap = current.left - (previous.left + previous.width)
    return gap >= max(8, min(previous.height, current.height) * 1.05)


def ocr_lines(image: Image.Image, language: str, timeout: float, mode: int, *, numeric_only: bool = False) -> list[list[Word]]:
    config = f"--psm {mode}"
    if numeric_only:
        config += " -c tessedit_char_whitelist=0123456789.,+-"
    try:
        data = pytesseract.image_to_data(
            image, lang=language, config=config, timeout=timeout,
            output_type=pytesseract.Output.DICT,
        )
    except (pytesseract.TesseractNotFoundError, pytesseract.TesseractError):
        raise PageFailure("OCR_UNAVAILABLE") from None
    except RuntimeError as error:
        raise PageFailure("OCR_TIMEOUT" if "timeout" in str(error).lower() else "OCR_ERROR") from None

    lines: dict[tuple[int, int, int], list[Word]] = defaultdict(list)
    for index, value in enumerate(data["text"]):
        word = value.replace("\x00", "").strip()
        if not word:
            continue
        key = tuple(data[key][index] for key in ("block_num", "par_num", "line_num"))
        try:
            score = float(data["conf"][index])
        except (TypeError, ValueError):
            score = -1
        lines[key].append(Word(
            word, *(data[column][index] for column in ("left", "top", "width", "height")),
            score if isfinite(score) and 0 <= score <= 100 else None,
        ))
    return list(lines.values())


def recognize(
    image: Image.Image, settings: Settings, *, dark_bands: Sequence[tuple[int, int, int, int]] = (),
) -> tuple[str, list[float]]:
    ordered = recognized_lines(image, settings, dark_bands=dark_bands)
    confidence = [word.confidence for line in ordered for word in line if word.confidence is not None]
    return "\n".join(assemble_line(line) for line in ordered), confidence


def recognized_lines(
    image: Image.Image, settings: Settings, *, dark_bands: Sequence[tuple[int, int, int, int]] = (),
) -> list[list[Word]]:
    timeout = settings.ocr_page_timeout_seconds
    deadline = perf_counter() + timeout
    lines = ocr_lines(image, settings.ocr_language, timeout, mode=6)
    for box in dark_bands:
        left, top, _, bottom = box
        in_band = [line for line in lines if top <= min(word.top + word.height / 2 for word in line) < bottom]
        if any(len(line) >= 3 for line in in_band):
            continue
        remaining = deadline - perf_counter()
        if remaining <= 0.05:
            break
        with ImageOps.expand(image.crop(box), border=10, fill=255) as cropped:
            try:
                extra = ocr_lines(cropped, settings.ocr_language, remaining, mode=7)
            except PageFailure:
                break  # A supplemental pass may time out after the main OCR already succeeded.
        if sum(map(len, extra)) > sum(map(len, in_band)):
            lines = [line for line in lines if line not in in_band]
            lines.extend([
                [Word(word.text, word.left + left - 10, word.top + top - 10, word.width, word.height, word.confidence)
                 for word in line] for line in extra
            ])
    return sorted(lines, key=lambda line: (min(word.top for word in line), min(word.left for word in line)))
