#!/usr/bin/env python
"""Measure how often a file is routed to the right pipeline.

Each file goes through the three steps an upload goes through: the type is
detected from the content, checked against the allow-list, and the file is
routed. The answer is compared with a label that says what should happen.

Two sources of labelled files:

- a set generated from code (default), labelled by how each file is built;
- your own files, labelled in a CSV file.

Usage:
    uv run python scripts/measure_routing.py
    uv run python scripts/measure_routing.py --json result.json
    uv run python scripts/measure_routing.py --write-samples /tmp/samples
    uv run python scripts/measure_routing.py --files DIR --labels labels.csv

The labels file has a header row with the columns ``file`` (path relative to
DIR), ``route`` (one of ocr, doc_processing, transcription, rejected) and,
optionally, ``group``. Keep it and the files outside this repository.

Nothing read from your files is printed or written: no file name, no folder
name and no content. A file is referred to by its row in the labels file. Each
file is routed as a temporary copy with a made-up name, which is then deleted.
The group column is printed, so do not put names in it.

The method and the latest result are in docs/guides/routing-accuracy.md.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import logging
import os
import random
import shutil
import struct
import sys
import tempfile
import zlib
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from PIL import Image, ImageDraw, ImageFont

from rag_processor.core.config import settings
from rag_processor.routing.mime import detect_mime_from_path
from rag_processor.routing.router import FileRouter

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator, Sequence

ROOT = Path(__file__).resolve().parents[1]

OCR = "ocr"
TEXT = "doc_processing"
TRANSCRIPTION = "transcription"
REJECTED = "rejected"
ROUTES = (OCR, TEXT, TRANSCRIPTION, REJECTED)

# Success metric in docs/planning/project-vision.md.
TARGET = 0.95

BORN_DIGITAL = "born-digital PDF"
NEEDS_OCR = "PDF that needs OCR"
OTHER = "other files"


@dataclass(frozen=True)
class Sample:
    """One generated file and what should happen to it.

    Attributes:
        category: Which of the three parts of the set it belongs to.
        group: Class of upload, one row of the result table.
        name: What sets it apart from the other files of its class.
        suffix: Extension an upload of this file would have.
        expected: Route it should take.
        content: The file.
    """

    category: str
    group: str
    name: str
    suffix: str
    expected: str
    content: bytes


@dataclass(frozen=True)
class Outcome:
    """What happened to one labelled file.

    Attributes:
        category: Part of the set, or empty for your own files.
        group: Class of upload.
        label: Sample name, or the row of the labels file.
        expected: Route from the label.
        predicted: Route the service chose.
    """

    category: str
    group: str
    label: str
    expected: str
    predicted: str

    @property
    def correct(self) -> bool:
        return self.expected == self.predicted


# =============================================================================
# Routing
# =============================================================================


def predict_route(path: Path, suffix: str, router: FileRouter) -> str:
    """Route a stored file the way an upload is routed.

    Args:
        path: The file on disk.
        suffix: Extension of the name it was uploaded under.
        router: The router the service uses.

    Returns:
        The pipeline, or ``rejected`` if the upload would be refused.
    """
    # Only the extension of a name matters to detection. A made-up name keeps the
    # real one out of anything that might be logged.
    name = f"upload{suffix}"
    # The same steps as _detect_allowed_type and _inspect_file in api/ingest.py.
    # The size limit is left out: it says nothing about routing.
    mime_type = detect_mime_from_path(path, name)
    if mime_type not in settings.allowed_mime_types:
        return REJECTED
    result = router.route_from_path(path, name, mime_type=mime_type)
    if result.rejection_reason:
        return REJECTED
    return result.pipeline.value


def score_samples(samples: Sequence[Sample]) -> list[Outcome]:
    """Route every generated sample.

    Args:
        samples: Files with their labels.

    Returns:
        One outcome per sample, in the same order.
    """
    router = FileRouter()
    outcomes: list[Outcome] = []
    with tempfile.TemporaryDirectory() as folder:
        for index, sample in enumerate(samples):
            path = Path(folder) / f"{index}.part"
            path.write_bytes(sample.content)
            outcomes.append(
                Outcome(
                    category=sample.category,
                    group=sample.group,
                    label=f"{sample.group}: {sample.name}",
                    expected=sample.expected,
                    predicted=predict_route(path, sample.suffix, router),
                )
            )
            path.unlink()
    return outcomes


class LabelsError(ValueError):
    """The labels file cannot be used. The message names no file."""


def score_folder(folder: Path, labels: Path) -> tuple[list[Outcome], list[str]]:
    """Route the files listed in a labels file.

    Args:
        folder: Folder that holds the files.
        labels: CSV file with the columns ``file``, ``route`` and optionally
            ``group``.

    Returns:
        The outcomes, and a note for each row that could not be scored.

    Raises:
        LabelsError: If the labels file cannot be read or has no usable header.
    """
    try:
        with labels.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        msg = f"The labels file cannot be read ({type(exc).__name__})."
        raise LabelsError(msg) from None
    if not rows or not {"file", "route"} <= set(rows[0]):
        msg = "The labels file needs a header row with the columns file and route."
        raise LabelsError(msg)

    router = FileRouter()
    outcomes: list[Outcome] = []
    skipped: list[str] = []
    with tempfile.TemporaryDirectory() as scratch:
        # Row 1 is the header, so these match the rows a spreadsheet shows.
        for number, row in enumerate(rows, start=2):
            name = (row.get("file") or "").strip()
            expected = (row.get("route") or "").strip().lower()
            if expected not in ROUTES:
                skipped.append(f"row {number}: route is not one of {', '.join(ROUTES)}")
                continue
            # #CRITICAL: Security: these are the owner's files, and their names can
            # be personal data. Libraries quote paths in errors and log lines.
            # #VERIFY: only a copy under a made-up name is routed, and
            # test_files_mode_prints_no_names checks the output.
            copy = Path(scratch) / f"{number}.part"
            try:
                source = folder / name
                if not name or not source.is_file():
                    skipped.append(f"row {number}: no such file")
                    continue
                shutil.copyfile(source, copy)
                predicted = predict_route(copy, source.suffix.lower(), router)
            except OSError as exc:
                # The message of an OSError quotes the path: keep only its type.
                skipped.append(f"row {number}: cannot be read ({type(exc).__name__})")
                continue
            finally:
                copy.unlink(missing_ok=True)
            outcomes.append(
                Outcome(
                    category="",
                    group=(row.get("group") or "").strip() or "all files",
                    label=f"row {number}",
                    expected=expected,
                    predicted=predicted,
                )
            )
    return outcomes, skipped


# =============================================================================
# Results
# =============================================================================


@dataclass(frozen=True)
class Tally:
    """Correct answers out of a number of files."""

    correct: int
    total: int

    @property
    def rate(self) -> float:
        return self.correct / self.total if self.total else 0.0

    def __str__(self) -> str:
        return f"{self.correct} of {self.total} ({self.rate:.1%})"


def tally(outcomes: Sequence[Outcome]) -> Tally:
    return Tally(sum(outcome.correct for outcome in outcomes), len(outcomes))


def by_group(outcomes: Sequence[Outcome]) -> dict[tuple[str, str], list[Outcome]]:
    groups: dict[tuple[str, str], list[Outcome]] = {}
    for outcome in outcomes:
        groups.setdefault((outcome.category, outcome.group), []).append(outcome)
    return groups


def summarize(outcomes: Sequence[Outcome]) -> dict[str, Tally]:
    """Tally the figures reported above the per-class table.

    Args:
        outcomes: What happened to each file.

    Returns:
        Tallies by name, in the order they are reported.
    """
    summary = {"all files": tally(outcomes)}
    pdfs = [item for item in outcomes if item.category in (BORN_DIGITAL, NEEDS_OCR)]
    if pdfs:
        summary["all PDFs"] = tally(pdfs)
    for category in (BORN_DIGITAL, NEEDS_OCR, OTHER):
        members = [item for item in outcomes if item.category == category]
        if members:
            summary[category] = tally(members)
    return summary


def format_report(outcomes: Sequence[Outcome]) -> str:
    """Render the result as Markdown.

    Args:
        outcomes: What happened to each file.

    Returns:
        Totals, the table per class, the kinds of error and the failed files.
    """
    lines = ["| Set | Correctly routed |", "| --- | --- |"]
    lines += [f"| {name} | {count} |" for name, count in summarize(outcomes).items()]

    groups = by_group(outcomes)
    mean = sum(tally(members).rate for members in groups.values()) / len(groups)
    lines += [
        "",
        f"Mean of the class rates: {mean:.1%}. Target: {TARGET:.0%}.",
        "",
        "| Class | Expected | Correct | Files | Rate |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for (_, group), members in groups.items():
        count = tally(members)
        expected = ", ".join(sorted({item.expected for item in members}))
        lines.append(
            f"| {group} | {expected} | {count.correct} | {count.total} "
            f"| {count.rate:.0%} |"
        )

    failures = [item for item in outcomes if not item.correct]
    missed = sum(item.expected == OCR and item.predicted == TEXT for item in failures)
    needless = sum(item.expected == TEXT and item.predicted == OCR for item in failures)
    lines += [
        "",
        f"- Needed OCR but sent to text extraction: {missed}",
        f"- Sent to OCR without needing it: {needless}",
        f"- Other errors: {len(failures) - missed - needless}",
    ]
    if failures:
        lines += ["", "| Failed | Expected | Chosen |", "| --- | --- | --- |"]
        lines += [
            f"| {item.label} | {item.expected} | {item.predicted} |"
            for item in failures
        ]
    return "\n".join(lines)


def to_json(outcomes: Sequence[Outcome]) -> str:
    """Render the figures and the failed files for another program.

    Args:
        outcomes: What happened to each file.

    Returns:
        A JSON document. It contains no file names.
    """
    return json.dumps(
        {
            "target": TARGET,
            "totals": {
                name: {"correct": count.correct, "total": count.total}
                for name, count in summarize(outcomes).items()
            },
            "failures": [
                {
                    "file": item.label,
                    "expected": item.expected,
                    "predicted": item.predicted,
                }
                for item in outcomes
                if not item.correct
            ],
        },
        indent=2,
    )


# =============================================================================
# Generated set: PDF building blocks
# =============================================================================

LETTER = (612, 792)
SLIDE = (960, 540)

_WORDS = (
    "account agreement amount annual approval budget change client contract "
    "data delivery department detail document estimate figure finance forecast "
    "group invoice item level manager market meeting method month notice office "
    "order payment period plan policy price process product project quarter rate "
    "record region report request result review risk schedule section service "
    "staff statement summary supplier system table team term total update value"
).split()


def _words(rng: random.Random, count: int) -> str:
    return " ".join(rng.choice(_WORDS) for _ in range(count))


def _prose(rng: random.Random, lines: int, words: int = 10) -> list[str]:
    return [_words(rng, words) for _ in range(lines)]


def _text(
    x: float,
    y: float,
    lines: Sequence[str],
    *,
    size: int = 10,
    mode: int = 0,
) -> bytes:
    """Content that shows lines of text. Rendering mode 3 is invisible."""
    shown = [f"({line}) Tj 0 {-size * 1.4:.1f} Td" for line in lines]
    operators = [f"BT /F1 {size} Tf {mode} Tr {x} {y} Td", *shown, "ET\n"]
    return "\n".join(operators).encode("latin-1")


def _draw(name: str, x: float, y: float, width: float, height: float) -> bytes:
    """Content that paints an image or form at a place on the page."""
    return f"q {width} 0 0 {height} {x} {y} cm /{name} Do Q\n".encode()


class _Pdf:
    """A PDF written object by object, with a correct cross-reference table."""

    def __init__(self) -> None:
        self._objects: list[bytes] = []
        self._pages: list[int] = []
        self._catalog = self.add(b"")
        self._tree = self.add(b"")
        self.font = self.add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    def add(self, body: bytes) -> int:
        self._objects.append(body)
        return len(self._objects)

    def stream(self, data: bytes, entries: bytes = b"", image_filter: str = "") -> int:
        if image_filter:
            packed, name = data, image_filter
        else:
            # A fast level: the pictures are large and their size does not matter.
            packed, name = zlib.compress(data, 1), "FlateDecode"
        return self.add(
            b"<< %s /Length %d /Filter /%s >>\nstream\n%s\nendstream"
            % (entries, len(packed), name.encode(), packed)
        )

    def image(self, image: Image.Image, *, jpeg: bool = False) -> int:
        colour = "DeviceRGB" if image.mode == "RGB" else "DeviceGray"
        bits = 1 if image.mode == "1" else 8
        entries = (
            f"/Type /XObject /Subtype /Image /Width {image.width} "
            f"/Height {image.height} /ColorSpace /{colour} /BitsPerComponent {bits}"
        ).encode()
        if jpeg:
            buffer = io.BytesIO()
            image.save(buffer, "JPEG", quality=60)
            return self.stream(buffer.getvalue(), entries, "DCTDecode")
        return self.stream(image.tobytes(), entries)

    def form(self, content: bytes, size: tuple[int, int] = LETTER) -> int:
        entries = (
            f"/Type /XObject /Subtype /Form /BBox [0 0 {size[0]} {size[1]}] "
            f"/Resources << /Font << /F1 {self.font} 0 R >> >>"
        ).encode()
        return self.stream(content, entries)

    def resources(self, xobjects: dict[str, int] | None = None) -> int:
        items = " ".join(f"/{name} {ref} 0 R" for name, ref in (xobjects or {}).items())
        return self.add(
            f"<< /Font << /F1 {self.font} 0 R >> /XObject << {items} >> >>".encode()
        )

    def page(
        self,
        content: bytes = b"",
        *,
        xobjects: dict[str, int] | None = None,
        size: tuple[int, int] = LETTER,
        rotate: int = 0,
        resources: int | None = None,
        annotations: Sequence[int] = (),
        crop: tuple[int, int, int, int] | None = None,
    ) -> None:
        if resources is None:
            resources = self.resources(xobjects)
        refs = " ".join(f"{ref} 0 R" for ref in annotations)
        cropped = f"/CropBox [{' '.join(map(str, crop))}] " if crop else ""
        self._pages.append(
            self.add(
                (
                    f"<< /Type /Page /Parent {self._tree} 0 R "
                    f"/MediaBox [0 0 {size[0]} {size[1]}] {cropped}/Rotate {rotate} "
                    f"/Contents {self.stream(content)} 0 R "
                    f"/Resources {resources} 0 R /Annots [{refs}] >>"
                ).encode()
            )
        )

    def build(self, catalog: bytes = b"") -> bytes:
        self._objects[self._catalog - 1] = b"<< /Type /Catalog /Pages %d 0 R %s >>" % (
            self._tree,
            catalog,
        )
        kids = " ".join(f"{ref} 0 R" for ref in self._pages)
        self._objects[self._tree - 1] = (
            f"<< /Type /Pages /Kids [{kids}] /Count {len(self._pages)} >>".encode()
        )
        document = bytearray(b"%PDF-1.5\n")
        offsets: list[int] = []
        for number, body in enumerate(self._objects, start=1):
            offsets.append(len(document))
            document += b"%d 0 obj\n%s\nendobj\n" % (number, body)
        start = len(document)
        size = len(self._objects) + 1
        document += b"xref\n0 %d\n0000000000 65535 f \n" % size
        document += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
        document += b"trailer\n<< /Size %d /Root %d 0 R >>\n" % (size, self._catalog)
        document += b"startxref\n%d\n%%%%EOF\n" % start
        return bytes(document)


# =============================================================================
# Generated set: pictures
# =============================================================================


def _scan(
    rng: random.Random,
    *,
    dpi: int = 75,
    noise: float = 0.0,
    skew: float = 0.0,
    bilevel: bool = False,
) -> Image.Image:
    """A picture of a printed page: text that exists only as pixels."""
    width, height = int(8.5 * dpi), 11 * dpi
    image = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=max(8, dpi // 7))
    for row in range(24):
        draw.text(
            (dpi * 0.8, dpi * 0.8 + row * dpi * 0.39),
            _words(rng, 9),
            fill=20,
            font=font,
        )
    if noise:
        speckle = Image.frombytes("L", image.size, rng.randbytes(width * height))
        image = Image.blend(image, speckle, noise)
    if skew:
        image = image.rotate(skew, fillcolor=255)
    return image.convert("1") if bilevel else image


def _photo(rng: random.Random, width: int = 510, height: int = 660) -> Image.Image:
    """A picture with no text in it."""
    image = Image.linear_gradient("L").resize((width, height)).convert("RGB")
    draw = ImageDraw.Draw(image)
    for _ in range(12):
        x, y = rng.randrange(width), rng.randrange(height)
        radius = rng.randrange(height // 20, height // 5)
        colour = (rng.randrange(256), rng.randrange(256), rng.randrange(256))
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=colour)
    return image


def _logo() -> Image.Image:
    image = Image.new("RGB", (120, 40), (20, 60, 120))
    ImageDraw.Draw(image).ellipse((8, 6, 36, 34), fill=(240, 180, 40))
    return image


# =============================================================================
# Generated set: born-digital PDFs
# =============================================================================


def _one_column(rng: random.Random, pages: int) -> bytes:
    pdf = _Pdf()
    for _ in range(pages):
        pdf.page(_text(72, 720, _prose(rng, 40)))
    return pdf.build()


def _two_columns(rng: random.Random, pages: int) -> bytes:
    pdf = _Pdf()
    for _ in range(pages):
        pdf.page(
            _text(50, 740, _prose(rng, 45, 6)) + _text(320, 740, _prose(rng, 45, 6))
        )
    return pdf.build()


def _table_content(rng: random.Random) -> bytes:
    grid = b"".join(
        f"{50 + 128 * column} {700 - 20 * row} 128 20 re S\n".encode()
        for row in range(30)
        for column in range(4)
    )
    cells = b"".join(
        _text(54 + 128 * column, 706 - 20 * row, [str(rng.randrange(10, 99999))])
        for row in range(30)
        for column in range(4)
    )
    return grid + cells


def _tables(rng: random.Random, pages: int) -> bytes:
    pdf = _Pdf()
    for _ in range(pages):
        pdf.page(_text(50, 740, [_words(rng, 4)], size=14) + _table_content(rng))
    return pdf.build()


def _slides(
    rng: random.Random,
    pages: int,
    *,
    background: bool = False,
    own_backgrounds: bool = False,
    logo: bool = False,
    pictures: str = "none",
) -> bytes:
    """Slides of a few words. ``pictures`` is none, one (small) or each.

    ``background`` is one picture behind every slide, as a theme draws it.
    ``own_backgrounds`` puts a different full-slide picture behind each.
    """
    pdf = _Pdf()
    shared: dict[str, int] = {}
    paint = b""
    if background:
        shared["Bg"] = pdf.image(_photo(rng, 480, 270))
        paint += _draw("Bg", 0, 0, *SLIDE)
    if logo:
        shared["Logo"] = pdf.image(_logo())
        paint += _draw("Logo", 820, 20, 120, 40)
    for number in range(pages):
        xobjects = dict(shared)
        content = paint
        if own_backgrounds:
            xobjects["Own"] = pdf.image(_photo(rng, 480, 270))
            content += _draw("Own", 0, 0, *SLIDE)
        if pictures == "each":
            xobjects["Pic"] = pdf.image(_photo(rng, 420, 320))
            content += _draw("Pic", 280, 20, 660, 400)
        elif pictures == "one" and number == 2:
            xobjects["Pic"] = pdf.image(_photo(rng, 320, 240))
            content += _draw("Pic", 520, 60, 380, 285)
        content += _text(60, 470, [_words(rng, 3)], size=32)
        content += _text(80, 380, [_words(rng, 2)], size=20)
        pdf.page(content, xobjects=xobjects, size=SLIDE)
    return pdf.build()


def _boxes(rows: int) -> bytes:
    return b"".join(
        f"220 {690 - 34 * row} 320 24 re S\n".encode() for row in range(rows)
    )


_FORM_LABELS = [
    "Full name",
    "Date of birth",
    "Street address",
    "City and postal code",
    "Telephone number",
    "Email address",
    "Employer name",
    "Account number",
    "Signature and date",
]


def _blank_form() -> bytes:
    pdf = _Pdf()
    content = _text(72, 750, ["APPLICATION FORM"], size=16) + _boxes(len(_FORM_LABELS))
    for row, label in enumerate(_FORM_LABELS):
        content += _text(60, 698 - 34 * row, [label])
    pdf.page(content)
    return pdf.build()


def _filled_form(rng: random.Random) -> bytes:
    """A fillable form: the answers are widgets, not page content."""
    pdf = _Pdf()
    content = _boxes(len(_FORM_LABELS))
    widgets: list[int] = []
    for row, label in enumerate(_FORM_LABELS):
        content += _text(60, 698 - 34 * row, [label])
        answer = _words(rng, 3)
        look = pdf.form(_text(2, 8, [answer]), (320, 24))
        widgets.append(
            pdf.add(
                (
                    f"<< /Type /Annot /Subtype /Widget /FT /Tx /T (field{row}) "
                    f"/V ({answer}) /Rect [220 {690 - 34 * row} 540 {714 - 34 * row}] "
                    f"/AP << /N {look} 0 R >> >>"
                ).encode()
            )
        )
    pdf.page(content, annotations=widgets)
    fields = " ".join(f"{ref} 0 R" for ref in widgets)
    return pdf.build(f"/AcroForm << /Fields [{fields}] >>".encode())


def _tick_sheet() -> bytes:
    """A form that is nearly all boxes, with a handful of characters."""
    pdf = _Pdf()
    content = _text(72, 750, ["CHECKLIST"], size=14) + b"".join(
        f"{80 + 40 * column} {690 - 30 * row} 14 14 re S\n".encode()
        for row in range(20)
        for column in range(10)
    )
    pdf.page(content + _text(72, 60, ["Initials"]))
    return pdf.build()


def _short_document(lines: Sequence[str], size: tuple[int, int] = LETTER) -> bytes:
    pdf = _Pdf()
    pdf.page(_text(40, size[1] - 80, lines), size=size)
    return pdf.build()


def _picture_cover(rng: random.Random, text_pages: int, *, back: bool = False) -> bytes:
    """A picture, then text pages and, with ``back``, another picture at the end."""
    pdf = _Pdf()

    def cover() -> None:
        picture = pdf.image(_photo(rng), jpeg=True)
        pdf.page(_draw("Cover", 0, 0, *LETTER), xobjects={"Cover": picture})

    cover()
    for _ in range(text_pages):
        pdf.page(_text(72, 720, _prose(rng, 40)))
    if back:
        cover()
    return pdf.build()


def _letterhead(rng: random.Random) -> bytes:
    """A note of one line under a banner picture."""
    pdf = _Pdf()
    banner = pdf.image(_photo(rng, 600, 120))
    pdf.page(
        _draw("Banner", 0, 672, 612, 120) + _text(72, 600, ["Please see attached."]),
        xobjects={"Banner": banner},
    )
    return pdf.build()


def _photo_inside(rng: random.Random, pages: int, at: int) -> bytes:
    """A report with one full-page photograph on page ``at`` (from 1)."""
    pdf = _Pdf()
    for number in range(1, pages + 1):
        if number == at:
            photo = pdf.image(_photo(rng), jpeg=True)
            pdf.page(_draw("Photo", 0, 0, *LETTER), xobjects={"Photo": photo})
        else:
            pdf.page(_text(72, 720, _prose(rng, 40)))
    return pdf.build()


def _over_background(rng: random.Random, pages: int, lines: int) -> bytes:
    """Real text over an image that covers the whole page."""
    pdf = _Pdf()
    background = pdf.image(_photo(rng))
    for _ in range(pages):
        pdf.page(
            _draw("Bg", 0, 0, *LETTER) + _text(72, 640, _prose(rng, lines)),
            xobjects={"Bg": background},
        )
    return pdf.build()


def _poster(rng: random.Random) -> bytes:
    pdf = _Pdf()
    background = pdf.image(_photo(rng))
    pdf.page(
        _draw("Bg", 0, 0, *LETTER) + _text(120, 400, ["Summer open day"], size=36),
        xobjects={"Bg": background},
    )
    return pdf.build()


def _with_logo(
    rng: random.Random, pages: int, lines: int, *, copies: bool = False
) -> bytes:
    """Text pages with a logo. ``copies`` stores the logo again for each page."""
    pdf = _Pdf()
    logo = pdf.image(_logo())
    for _ in range(pages):
        pdf.page(
            _draw("Logo", 440, 730, 120, 40) + _text(72, 690, _prose(rng, lines, 6)),
            xobjects={"Logo": pdf.image(_logo()) if copies else logo},
        )
    return pdf.build()


def _blank_pages(rng: random.Random, layout: str, lines: int = 40) -> bytes:
    """Build pages from ``layout``: T is a page of text, b is a blank page."""
    pdf = _Pdf()
    for kind in layout:
        pdf.page(_text(72, 720, _prose(rng, lines, 8)) if kind == "T" else b"")
    return pdf.build()


def _flowchart() -> bytes:
    pdf = _Pdf()
    content = b""
    for row, label in enumerate(["Start", "Check", "Approve", "Send", "Done"]):
        y = 680 - 110 * row
        content += f"220 {y} 160 50 re S 300 {y} m 300 {y - 60} l S\n".encode()
        content += _text(270, y + 22, [label], size=12)
    pdf.page(content)
    return pdf.build()


def _chart(rng: random.Random) -> bytes:
    pdf = _Pdf()
    bars = b"".join(
        f"{90 + 40 * index} 300 24 {rng.randrange(40, 380)} re f\n".encode()
        for index in range(12)
    )
    axis = b"80 700 m 80 300 l 580 300 l S\n"
    caption = _text(80, 260, _prose(rng, 3, 9))
    months = _text(90, 285, ["J   F   M   A   M   J   J   A   S   O   N   D"])
    pdf.page(axis + bars + caption + months)
    return pdf.build()


def _plan_drawing(rng: random.Random) -> bytes:
    """A technical drawing: thousands of strokes and a title block."""
    pdf = _Pdf()
    lines = b"".join(
        f"{rng.randrange(40, 570)} {rng.randrange(150, 750)} m "
        f"{rng.randrange(40, 570)} {rng.randrange(150, 750)} l S\n".encode()
        for _ in range(3000)
    )
    block = _text(
        360, 110, ["Ground floor plan", "Scale 1 to 100", "Drawing 4 revision B"]
    )
    pdf.page(b"0.2 w\n" + lines + block)
    return pdf.build()


def _outlined_text(rng: random.Random, pages: int, *, numbered: bool = False) -> bytes:
    """Text drawn as curves, as some design tools export it: no text to extract."""
    pdf = _Pdf()
    for number in range(1, pages + 1):
        shapes: list[str] = []
        for row in range(36):
            for column in range(60):
                x, y = 60 + 8 * column, 720 - 18 * row
                points = [rng.randrange(7) for _ in range(6)]
                curve = " ".join(
                    f"{x + dx} {y + dy}"
                    for dx, dy in zip(points[::2], points[1::2], strict=True)
                )
                shapes.append(f"{x} {y} m {curve} c h f")
        footer = _text(300, 30, [f"Page {number}"]) if numbered else b""
        pdf.page("\n".join(shapes).encode() + b"\n" + footer)
    return pdf.build()


# =============================================================================
# Generated set: scans and mixed documents
# =============================================================================


def _scanned_page(
    pdf: _Pdf,
    image: Image.Image,
    *,
    extra: bytes = b"",
    rotate: int = 0,
    jpeg: bool = False,
) -> None:
    """Add a page that is one picture. ``extra`` is content drawn after it."""
    ref = pdf.image(image, jpeg=jpeg)
    content = _draw("Im0", 0, 0, *LETTER) + extra
    pdf.page(content, xobjects={"Im0": ref}, rotate=rotate)


def _image_only(
    rng: random.Random,
    pages: int,
    *,
    dpi: int = 75,
    noise: float = 0.0,
    skew: float = 0.0,
    bilevel: bool = False,
) -> bytes:
    pdf = _Pdf()
    for _ in range(pages):
        image = _scan(rng, dpi=dpi, noise=noise, skew=skew, bilevel=bilevel)
        _scanned_page(pdf, image, jpeg=bool(noise))
    return pdf.build()


def _tiled_scan(rng: random.Random, pages: int) -> bytes:
    """Some scanners store a page as a stack of horizontal strips."""
    pdf = _Pdf()
    for _ in range(pages):
        image = _scan(rng)
        height = image.height // 8
        xobjects: dict[str, int] = {}
        content = b""
        for strip in range(8):
            box = (0, strip * height, image.width, (strip + 1) * height)
            xobjects[f"S{strip}"] = pdf.image(image.crop(box))
            content += _draw(f"S{strip}", 0, 792 - 99 * (strip + 1), 612, 99)
        pdf.page(content, xobjects=xobjects)
    return pdf.build()


def _ocr_layer(rng: random.Random) -> bytes:
    """The invisible text an OCR program puts over a scanned page."""
    return _text(60, 730, _prose(rng, 38, 9), size=11, mode=3)


def _searchable(rng: random.Random, pages: int) -> bytes:
    pdf = _Pdf()
    for _ in range(pages):
        _scanned_page(pdf, _scan(rng), extra=_ocr_layer(rng))
    return pdf.build()


def _searchable_in_form(rng: random.Random, pages: int) -> bytes:
    """OCRmyPDF places the text layer in a form of its own."""
    pdf = _Pdf()
    for _ in range(pages):
        image = pdf.image(_scan(rng))
        layer = pdf.form(_ocr_layer(rng))
        pdf.page(
            _draw("Im0", 0, 0, *LETTER) + b"q /Ocr Do Q\n",
            xobjects={"Im0": image, "Ocr": layer},
        )
    return pdf.build()


def _text_under_image(rng: random.Random, pages: int) -> bytes:
    """An older searchable layout: visible text, then the scan painted over it."""
    pdf = _Pdf()
    for _ in range(pages):
        image = pdf.image(_scan(rng))
        content = _text(60, 730, _prose(rng, 38, 9)) + _draw("Im0", 0, 0, *LETTER)
        pdf.page(content, xobjects={"Im0": image})
    return pdf.build()


def _rotated(rng: random.Random, angle: int, *, layer: bool = False) -> bytes:
    """A page scanned sideways and turned upright by the page's Rotate entry."""
    pdf = _Pdf()
    for _ in range(3):
        image = _scan(rng).rotate(angle, expand=True)
        ref = pdf.image(image)
        content = _draw("Im0", 0, 0, *reversed(LETTER))
        if layer:
            content += _text(40, 580, _prose(rng, 30, 10), mode=3)
        pdf.page(
            content,
            xobjects={"Im0": ref},
            size=(LETTER[1], LETTER[0]),
            rotate=angle,
        )
    return pdf.build()


def _stamped(rng: random.Random, pages: int, stamp: str) -> bytes:
    """A scan to which software later added a line of real text."""
    pdf = _Pdf()
    for number in range(1, pages + 1):
        line = stamp.format(page=number)
        _scanned_page(pdf, _scan(rng), extra=_text(40, 20, [line], size=8))
    return pdf.build()


def _duplex_scan(rng: random.Random) -> bytes:
    """A two-sided scan of one-sided paper: every back is a blank picture."""
    pdf = _Pdf()
    for _ in range(3):
        _scanned_page(pdf, _scan(rng))
        _scanned_page(pdf, Image.new("L", (637, 825), 250))
    return pdf.build()


def _scan_with_empty_pages(rng: random.Random) -> bytes:
    """A scan with pages that have no content at all, as after blank removal."""
    pdf = _Pdf()
    for _ in range(3):
        _scanned_page(pdf, _scan(rng))
        pdf.page()
    return pdf.build()


def _placed_scan(rng: random.Random, x: int, y: int, width: int, height: int) -> bytes:
    """A scan that does not fill its page."""
    pdf = _Pdf()
    image = pdf.image(_scan(rng))
    pdf.page(_draw("Im0", x, y, width, height), xobjects={"Im0": image})
    return pdf.build()


def _mixed(
    rng: random.Random,
    pages: int,
    scanned: Sequence[int],
    *,
    shared_resources: bool = False,
    same_scan: bool = False,
    overlay: str = "none",
) -> bytes:
    """Text pages, with the pages in ``scanned`` (from 1) replaced by scans.

    With ``same_scan`` they are one scanned page put in several times, so its
    picture is stored once. ``overlay`` is what was added to each scan: none,
    an OCR text layer (``ocr``) or a page number (``stamp``).
    """
    pdf = _Pdf()
    if same_scan:
        insert = pdf.image(_scan(rng))
        images = {f"Im{number}": insert for number in scanned}
    else:
        images = {f"Im{number}": pdf.image(_scan(rng)) for number in scanned}
    # Some generators list every picture and font in one dictionary for all pages.
    resources = pdf.resources(images) if shared_resources else None
    for number in range(1, pages + 1):
        if number in scanned:
            name = f"Im{number}"
            content = _draw(name, 0, 0, *LETTER)
            if overlay == "ocr":
                content += _ocr_layer(rng)
            elif overlay == "stamp":
                content += _text(540, 20, [str(number)], size=8)
            pdf.page(
                content,
                xobjects={name: images[name]},
                resources=resources,
            )
        else:
            pdf.page(_text(72, 720, _prose(rng, 40)), resources=resources)
    return pdf.build()


def _cropped_scan_among_text(rng: random.Random, pages: int, at: int) -> bytes:
    """Page ``at`` is a scan on a sheet twice its size, cropped to the scan."""
    pdf = _Pdf()
    for number in range(1, pages + 1):
        if number == at:
            pdf.page(
                _draw("Im0", 306, 396, *LETTER),
                xobjects={"Im0": pdf.image(_scan(rng))},
                size=(LETTER[0] * 2, LETTER[1] * 2),
                crop=(306, 396, 918, 1188),
            )
        else:
            pdf.page(_text(72, 720, _prose(rng, 40)))
    return pdf.build()


def _receipts_after_form(rng: random.Random) -> bytes:
    """A typed claim, then photographed receipts that do not fill their pages."""
    pdf = _Pdf()
    pdf.page(_text(72, 720, _prose(rng, 30)))
    for _ in range(3):
        receipt = pdf.image(_scan(rng))
        pdf.page(_draw("Im0", 150, 150, 310, 520), xobjects={"Im0": receipt})
    return pdf.build()


def _landscape_scan_appended(rng: random.Random) -> bytes:
    """A scanned sheet lying sideways, fitted onto the last upright page."""
    pdf = _Pdf()
    for _ in range(5):
        pdf.page(_text(72, 720, _prose(rng, 40)))
    sheet = pdf.image(_scan(rng).rotate(90, expand=True))
    pdf.page(_draw("Im0", 0, 159, 612, 473), xobjects={"Im0": sheet})
    return pdf.build()


def _unmapped_text(pages: Sequence[tuple[int, str]]) -> bytes:
    """Pages of glyphs from a font that does not say which characters they are.

    Args:
        pages: For each page, the number of such glyphs and ordinary text.
    """
    pdf = _Pdf()
    descriptor = pdf.add(
        b"<< /Type /FontDescriptor /FontName /AAAAAA+Own /Flags 4 "
        b"/FontBBox [0 0 1000 1000] /ItalicAngle 0 /Ascent 800 /Descent -200 "
        b"/CapHeight 700 /StemV 80 >>"
    )
    descendant = pdf.add(
        b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /AAAAAA+Own "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
        b"/FontDescriptor %d 0 R /DW 500 >>" % descriptor
    )
    font = pdf.add(
        b"<< /Type /Font /Subtype /Type0 /BaseFont /AAAAAA+Own "
        b"/Encoding /Identity-H /DescendantFonts [%d 0 R] >>" % descendant
    )
    resources = pdf.add(b"<< /Font << /F1 %d 0 R /F2 %d 0 R >> >>" % (pdf.font, font))
    for glyphs, plain in pages:
        codes = [f"{3 + index % 80:04X}" for index in range(glyphs)]
        rows = ["".join(codes[at : at + 50]) for at in range(0, glyphs, 50)]
        shown = " ".join(f"<{row}> Tj 0 -14 Td" for row in rows)
        content = f"BT /F2 10 Tf 72 720 Td {shown} ET\n".encode()
        content += _text(72, 80, [plain]) if plain else b""
        pdf.page(content, resources=resources)
    return pdf.build()


# =============================================================================
# Generated set: everything that is not a PDF
# =============================================================================


def _encoded(
    rng: random.Random,
    kind: str,
    mode: str = "RGB",
    *,
    frames: int = 1,
    lossless: bool = False,
    progressive: bool = False,
) -> bytes:
    images = [_photo(rng, 160, 200).convert(mode) for _ in range(frames)]
    buffer = io.BytesIO()
    images[0].save(
        buffer,
        kind,
        save_all=frames > 1,
        append_images=images[1:],
        lossless=lossless,
        progressive=progressive,
    )
    return buffer.getvalue()


def _wav_extensible() -> bytes:
    """WAV with the extensible format block, as Windows recorders write it."""
    pcm = bytes.fromhex("0100000000001000800000aa00389b71")
    fmt = struct.pack("<HHIIHHHHI", 0xFFFE, 1, 8000, 16000, 2, 16, 22, 16, 4) + pcm
    data = b"\x01\x02" * 800
    body = b"WAVE" + b"".join(
        name + struct.pack("<I", len(part)) + part
        for name, part in ((b"fmt ", fmt), (b"data", data))
    )
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _iso_media(brand: bytes) -> bytes:
    ftyp = brand + struct.pack(">I", 0) + brand + b"isom"
    free = struct.pack(">I", 8) + b"free"
    data = struct.pack(">I", 208) + b"mdat" + b"\0" * 200
    return struct.pack(">I", 8 + len(ftyp)) + b"ftyp" + ftyp + free + data


def _other_samples() -> Iterator[tuple[str, str, str, str, bytes]]:
    """Files of every accepted type, and some that are not accepted."""
    from tests.unit import file_samples as samples

    rng = random.Random("images")
    images: list[tuple[str, str, bytes]] = [
        ("PNG", ".png", _encoded(rng, "PNG")),
        ("PNG with transparency", ".png", _encoded(rng, "PNG", "RGBA")),
        ("JPEG", ".jpg", _encoded(rng, "JPEG")),
        ("progressive JPEG", ".jpeg", _encoded(rng, "JPEG", progressive=True)),
        ("CMYK JPEG", ".jpg", _encoded(rng, "JPEG", "CMYK")),
        ("GIF", ".gif", _encoded(rng, "GIF", "P")),
        ("animated GIF", ".gif", _encoded(rng, "GIF", "P", frames=3)),
        ("lossy WebP", ".webp", _encoded(rng, "WEBP")),
        ("lossless WebP", ".webp", _encoded(rng, "WEBP", lossless=True)),
        ("TIFF", ".tif", _encoded(rng, "TIFF", "L")),
        ("multi-page TIFF", ".tiff", _encoded(rng, "TIFF", "L", frames=3)),
    ]
    audio = [
        ("WAV", ".wav", samples.wav()),
        ("WAV, extensible", ".wav", _wav_extensible()),
        ("MP3", ".mp3", samples.mp3()),
        ("MP3 with cover art", ".mp3", samples.mp3_with_cover_art()),
        ("M4A", ".m4a", samples.m4a()),
        ("M4A with a generic brand", ".m4a", _iso_media(b"mp42")),
        ("Ogg Opus", ".ogg", samples.ogg()),
        ("Ogg Vorbis", ".ogg", b"OggS\0\x02" + b"\0" * 20 + b"\x01\x1e\x01vorbis"),
        ("FLAC", ".flac", samples.flac()),
    ]
    video = [
        ("MP4", ".mp4", samples.mp4()),
        ("MP4, version 2 brand", ".mp4", _iso_media(b"mp42")),
        ("M4V", ".m4v", samples.m4v()),
        ("QuickTime", ".mov", samples.mov()),
        ("WebM", ".webm", samples.webm()),
    ]
    office = [
        ("DOCX", ".docx", samples.ooxml("word/document.xml")),
        ("XLSX", ".xlsx", samples.ooxml("xl/workbook.xml")),
        ("PPTX", ".pptx", samples.ooxml("ppt/presentation.xml")),
        ("DOC", ".doc", samples.legacy_doc()),
        ("XLS", ".xls", samples.legacy_office("Workbook", "Microsoft Excel")),
        (
            "PPT",
            ".ppt",
            samples.legacy_office("PowerPoint Document", "Microsoft Office PowerPoint"),
        ),
    ]
    note = "Zürich café notes, très bien.\r\nSecond line of the note.\r\n"
    text = [
        ("plain text", ".txt", b"Meeting notes.\nActions are listed below.\n" * 5),
        ("UTF-8 with a mark", ".txt", note.encode("utf-8-sig")),
        ("UTF-16", ".txt", note.encode("utf-16")),
        ("Latin-1", ".txt", note.encode("latin-1")),
        ("mail pasted as text", ".txt", b"From: a@example.com\nSubject: hi\n\nHi\n"),
        ("Markdown", ".md", samples.MARKDOWN),
        ("Markdown with code", ".md", samples.MARKDOWN_WITH_PYTHON),
        ("CSV", ".csv", samples.CSV),
        ("CSV with semicolons", ".csv", b"name;price\nbolt;2,50\nnut;0,10\n"),
    ]
    heic = b"heic" + struct.pack(">I", 0) + b"mif1heic"
    elf = b"\x7fELF\x02\x01\x01" + b"\0" * 9 + struct.pack("<HHI", 2, 62, 1)
    refused = [
        ("ZIP archive", ".zip", samples.zip_of("notes.txt")),
        ("HTML page", ".html", b"<!DOCTYPE html><html><body><p>x</p></body></html>"),
        ("program named .pdf", ".pdf", elf + b"\0" * 200),
        ("HEIC photo", ".heic", struct.pack(">I", 8 + len(heic)) + b"ftyp" + heic),
    ]
    for group, expected, files in (
        ("images", OCR, images),
        ("audio", TRANSCRIPTION, audio),
        ("video", TRANSCRIPTION, video),
        ("office files", TEXT, office),
        ("text and CSV", TEXT, text),
        ("types that are not accepted", REJECTED, refused),
    ):
        for name, suffix, content in files:
            yield group, name, suffix, expected, content


# =============================================================================
# Generated set: the list
# =============================================================================

_Build = tuple[str, "Callable[[random.Random], bytes]"]


def _born_digital_classes() -> dict[str, list[_Build]]:
    receipt = ["CORNER SHOP", "Bread 2.10", "Milk 1.40", "TOTAL 3.50"]
    return {
        "text, one column": [
            ("1 page", partial(_one_column, pages=1)),
            ("4 pages", partial(_one_column, pages=4)),
            ("40 pages", partial(_one_column, pages=40)),
        ],
        "text, two columns": [
            ("1 page", partial(_two_columns, pages=1)),
            ("6 pages", partial(_two_columns, pages=6)),
            ("15 pages", partial(_two_columns, pages=15)),
        ],
        "mostly tables": [
            ("1 page", partial(_tables, pages=1)),
            ("5 pages", partial(_tables, pages=5)),
            ("12 pages", partial(_tables, pages=12)),
        ],
        "slides with little text": [
            ("plain", partial(_slides, pages=8)),
            ("theme background", partial(_slides, pages=12, background=True)),
            ("small logo", partial(_slides, pages=10, logo=True)),
            ("one small photo", partial(_slides, pages=6, pictures="one")),
            ("a photo on each", partial(_slides, pages=6, pictures="each")),
            (
                "own background on each",
                partial(_slides, pages=8, own_backgrounds=True),
            ),
        ],
        "forms": [
            ("blank", lambda _: _blank_form()),
            ("filled in", _filled_form),
            ("tick boxes", lambda _: _tick_sheet()),
        ],
        "short documents": [
            ("one line", lambda _: _short_document(["Please see attached."])),
            ("title page", lambda _: _short_document(["Annual Report"])),
            ("receipt", lambda _: _short_document(receipt, (226, 400))),
            ("under a letterhead banner", _letterhead),
        ],
        "picture cover, then text": [
            ("1 text page", partial(_picture_cover, text_pages=1)),
            ("4 text pages", partial(_picture_cover, text_pages=4)),
            ("29 text pages", partial(_picture_cover, text_pages=29)),
            ("front and back cover", partial(_picture_cover, text_pages=6, back=True)),
        ],
        "full-page photo inside": [
            ("page 3 of 6", partial(_photo_inside, pages=6, at=3)),
            ("last of 12", partial(_photo_inside, pages=12, at=12)),
        ],
        "text over a full-page background": [
            ("5-page report", partial(_over_background, pages=5, lines=30)),
            ("1-page letter", partial(_over_background, pages=1, lines=12)),
            ("poster headline", _poster),
        ],
        "logo on every page": [
            ("report", partial(_with_logo, pages=6, lines=30)),
            ("brief pages", partial(_with_logo, pages=6, lines=1)),
            (
                "logo stored per page",
                partial(_with_logo, pages=4, lines=30, copies=True),
            ),
            ("one-line letter", partial(_with_logo, pages=1, lines=1, copies=True)),
        ],
        "blank pages": [
            ("3 after the text", partial(_blank_pages, layout="Tbbb")),
            ("every other page", partial(_blank_pages, layout="TbTbTbTbTb")),
            ("short text", partial(_blank_pages, layout="Tb", lines=1)),
        ],
        "vector drawings with labels": [
            ("flowchart", lambda _: _flowchart()),
            ("bar chart", _chart),
            ("floor plan", _plan_drawing),
        ],
    }


def _ocr_classes() -> dict[str, list[_Build]]:
    stamp = "Signing envelope ID 4F2A91C7-8B3D-4E11-A6F0-2C9D5E7B1A44 page {page}"
    return {
        "scan, image only": [
            ("1 page", partial(_image_only, pages=1)),
            ("5 pages", partial(_image_only, pages=5)),
            ("25 pages", partial(_image_only, pages=25)),
            ("black and white", partial(_image_only, pages=3, bilevel=True)),
            ("in strips", partial(_tiled_scan, pages=2)),
        ],
        "scan with an invisible OCR layer": [
            ("1 page", partial(_searchable, pages=1)),
            ("12 pages", partial(_searchable, pages=12)),
            ("layer in a form", partial(_searchable_in_form, pages=3)),
            ("text under the image", partial(_text_under_image, pages=3)),
        ],
        "scan, noisy": [
            ("1 page", partial(_image_only, pages=1, noise=0.25)),
            ("4 pages", partial(_image_only, pages=4, noise=0.4)),
        ],
        "scan, rotated": [
            ("turned 90", partial(_rotated, angle=90)),
            ("turned 270", partial(_rotated, angle=270)),
            ("skewed 3 degrees", partial(_image_only, pages=2, skew=3.0)),
            ("turned, with OCR layer", partial(_rotated, angle=90, layer=True)),
        ],
        "scan, low resolution": [
            ("50 dpi", partial(_image_only, pages=2, dpi=50)),
            ("36 dpi", partial(_image_only, pages=2, dpi=36)),
        ],
        "scan with a digital stamp": [
            ("page number", partial(_stamped, pages=4, stamp="{page}")),
            ("received date", partial(_stamped, pages=2, stamp="Received 12 May")),
            ("signing envelope line", partial(_stamped, pages=3, stamp=stamp)),
        ],
        "scan with blank pages": [
            ("blank backs", _duplex_scan),
            ("empty pages", _scan_with_empty_pages),
        ],
        "scan that does not fill the page": [
            ("with margins", partial(_placed_scan, x=30, y=40, width=552, height=712)),
            (
                "small receipt",
                partial(_placed_scan, x=200, y=300, width=200, height=360),
            ),
        ],
        "mixed, half scanned": [
            ("2 of 4 pages", partial(_mixed, pages=4, scanned=[3, 4])),
            ("every other of 20", partial(_mixed, pages=20, scanned=range(2, 21, 2))),
        ],
        "mixed, scans in the middle": [
            ("8 of 60", partial(_mixed, pages=60, scanned=range(26, 34))),
            ("1 of 100", partial(_mixed, pages=100, scanned=[50])),
            ("3 of 200", partial(_mixed, pages=200, scanned=[101, 102, 103])),
            (
                "2 of 80, shared resources",
                partial(_mixed, pages=80, scanned=[38, 39], shared_resources=True),
            ),
            (
                "one insert twice in 8",
                partial(_mixed, pages=8, scanned=[4, 7], same_scan=True),
            ),
            ("cropped page, 1 of 6", partial(_cropped_scan_among_text, pages=6, at=4)),
            (
                "stamped annex, 2 of 40",
                partial(_mixed, pages=40, scanned=[11, 12], overlay="stamp"),
            ),
            (
                "searchable annex, 2 of 40",
                partial(_mixed, pages=40, scanned=[11, 12], overlay="ocr"),
            ),
        ],
        "mixed, scans at the end": [
            ("signed last page of 9", partial(_mixed, pages=9, scanned=[9])),
            ("last 5 of 40", partial(_mixed, pages=40, scanned=range(36, 41))),
            ("12 after 3 text", partial(_mixed, pages=15, scanned=range(4, 16))),
        ],
        "mixed, scanned first page": [
            ("letter before 6 pages", partial(_mixed, pages=7, scanned=[1])),
            ("letter before 1 page", partial(_mixed, pages=2, scanned=[1])),
        ],
        "mixed, pictures smaller than the page": [
            ("receipts after a typed form", _receipts_after_form),
            ("landscape scan appended", _landscape_scan_appended),
        ],
        "text in an unmapped font": [
            ("4 pages", lambda _: _unmapped_text([(2000, "")] * 4)),
        ],
        "text drawn as outlines": [
            ("1 page", partial(_outlined_text, pages=1)),
            ("3 pages", partial(_outlined_text, pages=3)),
            ("with page numbers", partial(_outlined_text, pages=3, numbered=True)),
        ],
    }


def generate_samples() -> list[Sample]:
    """Build the labelled set. The same code always gives the same files.

    Returns:
        The samples, grouped by class.
    """
    # Audio, video, Office and text files come from the builders the tests use.
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from tests.unit import file_samples as builders

    result: list[Sample] = []
    for category, expected, classes in (
        (BORN_DIGITAL, TEXT, _born_digital_classes()),
        (NEEDS_OCR, OCR, _ocr_classes()),
    ):
        for group, entries in classes.items():
            for name, build in entries:
                rng = random.Random(f"{group}/{name}")
                result.append(
                    Sample(category, group, name, ".pdf", expected, build(rng))
                )

    unreadable = [
        ("password-protected", builders.encrypted_pdf()),
        ("cut off", builders.text_pdf()[:300]),
        ("no pages", builders.pdf()),
    ]
    result += [
        Sample(OTHER, "unreadable PDF", name, ".pdf", REJECTED, content)
        for name, content in unreadable
    ]
    result += [
        Sample(OTHER, group, name, suffix, expected, content)
        for group, name, suffix, expected, content in _other_samples()
    ]
    return result


def write_samples(samples: Sequence[Sample], folder: Path) -> None:
    """Save the generated set and its labels file, to look at or to score again.

    Args:
        samples: The generated set.
        folder: Where to write. Created if missing.
    """
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "labels.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["file", "route", "group"])
        for index, sample in enumerate(samples):
            name = f"{index:03d}{sample.suffix}"
            (folder / name).write_bytes(sample.content)
            writer.writerow([name, sample.expected, sample.group])


# =============================================================================
# Command line
# =============================================================================


@contextlib.contextmanager
def _quiet() -> Generator[None]:
    """Keep log lines off the terminal. They can quote what is in a file.

    The PDF probe runs in a child process with its own logging. The fork server
    that starts the children inherits standard output and standard error as they
    are at the first probe, so both are redirected for the whole run. Logging is
    put back as it was afterwards, for callers in the same process.
    """
    disabled = logging.root.manager.disable
    configured = structlog.is_configured()
    previous = structlog.get_config()
    logging.disable(logging.CRITICAL)
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL),
    )
    sys.stdout.flush()
    sys.stderr.flush()
    saved = {descriptor: os.dup(descriptor) for descriptor in (1, 2)}
    try:
        with Path(os.devnull).open("w", encoding="utf-8") as sink:
            for descriptor in saved:
                os.dup2(sink.fileno(), descriptor)
            yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        for descriptor, copy in saved.items():
            os.dup2(copy, descriptor)
            os.close(copy)
        logging.disable(disabled)
        if configured:
            structlog.configure(**previous)
        else:
            structlog.reset_defaults()


class _Arguments(argparse.Namespace):
    files: Path | None = None
    labels: Path | None = None
    json: Path | None = None
    write_samples: Path | None = None


def main(argv: Sequence[str] | None = None) -> int:
    """Measure routing accuracy and print the report.

    Args:
        argv: Arguments, or None to read the command line.

    Returns:
        0 when the measurement ran, 2 when the arguments or labels are unusable.
    """
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--files", type=Path, help="Folder with your own files")
    parser.add_argument("--labels", type=Path, help="CSV that labels those files")
    parser.add_argument("--json", type=Path, help="Also write the figures here")
    parser.add_argument(
        "--write-samples", type=Path, help="Save the generated set and stop"
    )
    args = parser.parse_args(argv, namespace=_Arguments())
    if (args.files is None) != (args.labels is None):
        parser.error("--files and --labels go together")

    if args.write_samples is not None:
        write_samples(generate_samples(), args.write_samples)
        return 0

    skipped: list[str] = []
    try:
        with _quiet():
            if args.files is not None and args.labels is not None:
                outcomes, skipped = score_folder(args.files, args.labels)
            else:
                outcomes = score_samples(generate_samples())
    except LabelsError as exc:
        print(exc, file=sys.stderr)
        return 2

    for note in skipped:
        print(f"Not scored, {note}")
    if not outcomes:
        print("No file could be scored.", file=sys.stderr)
        return 2
    print(format_report(outcomes))
    if args.json is not None:
        args.json.write_text(to_json(outcomes) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
