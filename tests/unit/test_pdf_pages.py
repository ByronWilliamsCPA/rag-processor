"""Tests for deciding, page by page, whether a PDF needs OCR."""

from __future__ import annotations

import io
import random
import subprocess
import sys
from functools import partial
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock

import pytest

from rag_processor.models.job import FileClassification
from rag_processor.routing import pdf_probe
from rag_processor.routing.classifier import ClassificationResult, FileClassifier
from rag_processor.routing.pdf_probe import (
    PicturePage,
    measure_text,
    probe_pdf,
)
from tests.unit.routing_set import measure

SCANNED = FileClassification.SCANNED_PDF
BORN_DIGITAL = FileClassification.BORN_DIGITAL_PDF


def _rng() -> random.Random:
    return random.Random("pdf-pages")


def _classify(content: bytes) -> ClassificationResult:
    return FileClassifier().classify_from_bytes(content, "file.pdf")


def _count_reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record the number of every page that gets parsed."""
    read: list[int] = []
    original = pdf_probe._read_page

    def counting(page):
        read.append(page.page_number)
        return original(page)

    monkeypatch.setattr(pdf_probe, "_read_page", counting)
    return read


class TestScannedPagesAmongText:
    """A few dense pages must not hide pages that only OCR can read."""

    def test_one_scanned_page_after_dense_pages(self) -> None:
        """The average is far above the threshold, the last page still counts."""
        result = _classify(measure._mixed(_rng(), pages=9, scanned=[9]))

        assert result.classification == SCANNED
        assert result.details["chars_per_page"] > 1000
        assert result.details["pages_needing_ocr"] == 1
        assert result.confidence == "medium"

    @pytest.mark.parametrize(
        ("pages", "scanned", "shared"),
        [
            (100, [50], False),
            (200, [101, 102, 103], False),
            (80, [38, 39], True),
        ],
        ids=["one-of-100", "three-of-200", "shared-resources"],
    )
    def test_pages_the_sample_steps_over_are_found(
        self, pages: int, scanned: list[int], shared: bool
    ) -> None:
        """None of these pages is in an even sample of ten."""
        assert not {page - 1 for page in scanned} & set(pdf_probe._spread(pages, 10))
        content = measure._mixed(_rng(), pages, scanned, shared_resources=shared)

        result = _classify(content)

        assert result.classification == SCANNED
        assert result.details["sampled_pages"] == 10

    def test_search_parses_a_bounded_number_of_pages(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every page outside the sample looks like a picture here."""
        read = _count_reads(monkeypatch)
        pdf = measure._Pdf()
        background = {"Bg": pdf.image(measure._photo(_rng(), 60, 80))}
        for _ in range(60):
            pdf.page(measure._draw("Bg", 0, 0, 612, 792), xobjects=background)

        measure_text(io.BytesIO(pdf.build()), max_pages=4)

        assert len(read) == 8

    def test_no_search_when_the_sample_already_shows_a_scan(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Looking further could not change the answer."""
        read = _count_reads(monkeypatch)

        result = measure_text(
            io.BytesIO(measure._image_only(_rng(), pages=25)), max_pages=10
        )

        assert len(read) == 10
        assert result.sampled_pages == 10


class TestScarceText:
    """Little text is not the same as a scan."""

    @pytest.mark.parametrize(
        "content",
        [
            partial(measure._short_document, ["Please see attached."]),
            partial(measure._slides, _rng(), 8),
            partial(measure._slides, _rng(), 8, background=True),
            partial(measure._slides, _rng(), 8, logo=True),
        ],
        ids=["short-letter", "slides", "theme-background", "logo"],
    )
    def test_text_with_nothing_else_to_read_is_born_digital(self, content) -> None:
        result = _classify(content())

        assert result.classification == BORN_DIGITAL
        assert result.details["chars_per_page"] < 50
        assert result.confidence == "medium"

    @pytest.mark.parametrize(
        "content",
        [
            partial(measure._slides, _rng(), 6, pictures="each"),
            partial(measure._outlined_text, _rng(), 2, numbered=True),
            partial(measure._stamped, _rng(), 3, stamp="{page}"),
            partial(measure._blank_pages, _rng(), "bb"),
        ],
        ids=["pictures", "drawn-text", "stamped-scan", "nothing-at-all"],
    )
    def test_text_that_may_be_elsewhere_goes_to_ocr(self, content) -> None:
        assert _classify(content()).classification == SCANNED

    def test_repeated_pictures_are_not_counted(self) -> None:
        """A background on every page is decoration, however large."""
        content = measure._slides(_rng(), 5, background=True, logo=True)

        result = measure_text(io.BytesIO(content), max_pages=10)

        assert result.picture_pages == ()


class TestInvisibleText:
    """The text layer of a searchable scan does not make it born-digital."""

    @pytest.mark.parametrize(
        "build",
        [measure._searchable, measure._searchable_in_form],
        ids=["in-the-page", "in-a-form"],
    )
    def test_searchable_scan_is_scanned(self, build) -> None:
        content = build(_rng(), 2)

        text = measure_text(io.BytesIO(content), max_pages=10)
        result = _classify(content)

        assert text.sampled_chars > 2000
        assert all(page.hidden_text for page in text.picture_pages)
        assert result.classification == SCANNED

    def test_visible_text_over_a_picture_is_born_digital(self) -> None:
        content = measure._over_background(_rng(), pages=1, lines=12)

        text = measure_text(io.BytesIO(content), max_pages=10)

        assert [page.hidden_text for page in text.picture_pages] == [False]
        assert _classify(content).classification == BORN_DIGITAL


class TestCover:
    """A picture alone on page one of a longer document is its cover."""

    def test_cover_before_text_is_born_digital(self) -> None:
        result = _classify(measure._picture_cover(_rng(), text_pages=3))

        assert result.classification == BORN_DIGITAL
        assert result.details["pages_needing_ocr"] == 0

    def test_single_page_picture_is_not_a_cover(self) -> None:
        content = measure._image_only(_rng(), pages=1)

        assert _classify(content).classification == SCANNED

    def test_searchable_first_page_is_not_a_cover(self) -> None:
        """A scanned page one with a text layer is not artwork."""
        pdf = measure._Pdf()
        measure._scanned_page(
            pdf, measure._scan(_rng()), extra=measure._ocr_layer(_rng())
        )
        pdf.page(measure._text(72, 720, measure._prose(_rng(), 40)))

        assert _classify(pdf.build()).classification == SCANNED


class TestGeometry:
    """Coverage is the share of the page, wherever the page sits."""

    @pytest.mark.parametrize(
        ("image", "share"),
        [
            ({"x0": 100, "x1": 712, "top": 200, "bottom": 992}, 1.0),
            ({"x0": 0, "x1": 900, "top": 0, "bottom": 1200}, 1.0),
            ({"x0": 100, "x1": 712, "top": 200, "bottom": 596}, 0.5),
            ({"x0": 800, "x1": 900, "top": 0, "bottom": 100}, 0.0),
        ],
        ids=["exact", "bleeds-over", "half", "outside"],
    )
    def test_share_of_an_offset_page(
        self, image: dict[str, float], share: float
    ) -> None:
        bbox = (100, 200, 712, 992)

        assert pdf_probe._share_of_page(image, bbox) == pytest.approx(share)

    def test_page_without_area_has_no_share(self) -> None:
        image = {"x0": 0, "x1": 1, "top": 0, "bottom": 1}

        assert pdf_probe._share_of_page(image, (0, 0, 0, 0)) == 0.0


def _wrapped_in_forms(pages: int, scanned: int, *, strokes: int) -> bytes:
    """Every page is drawn by one form, as some merging tools write them."""
    rng = _rng()
    pdf = measure._Pdf()
    for number in range(1, pages + 1):
        if number == scanned:
            scan = pdf.image(measure._scan(rng))
            resources = pdf.resources({"Im0": scan})
            form = pdf.stream(
                measure._draw("Im0", 0, 0, *measure.LETTER),
                b"/Type /XObject /Subtype /Form /BBox [0 0 612 792] "
                b"/Resources %d 0 R" % resources,
            )
        else:
            lines = b"".join(
                b"%d %d m %d %d l S\n" % tuple(rng.randrange(600) for _ in range(4))
                for _ in range(strokes)
            )
            form = pdf.form(lines + measure._text(72, 720, measure._prose(rng, 40)))
        pdf.page(b"q /Page Do Q\n", xobjects={"Page": form})
    return pdf.build()


class TestPagesWrappedInForms:
    """A short page that draws a long form is not taken for a picture."""

    def test_long_forms_are_not_read_outside_the_sample(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reading them would double the time a long document takes."""
        content = _wrapped_in_forms(pages=40, scanned=0, strokes=200)
        read = _count_reads(monkeypatch)

        result = _classify(content)

        assert result.classification == BORN_DIGITAL
        assert len(read) == 10

    def test_a_scan_wrapped_in_a_form_is_still_found(self) -> None:
        assert 11 - 1 not in pdf_probe._spread(40, 10)
        content = _wrapped_in_forms(pages=40, scanned=11, strokes=200)

        result = _classify(content)

        assert result.classification == SCANNED
        assert result.details["pages_needing_ocr"] == 1


def _cropped_scan_after_text(crop: str, *, rotate: int = 0, origin: int = 0) -> bytes:
    """A text page, then a scan on a sheet twice its size, cropped to the scan."""
    pdf = measure._Pdf()
    pdf.page(measure._text(72, 720, measure._prose(_rng(), 40)))
    scan = pdf.image(measure._scan(_rng()))
    left, bottom = origin + 306, origin + 396
    content = measure._draw("Im0", left, bottom, 612, 792)
    boxes = f"/MediaBox [{origin} {origin} {origin + 1224} {origin + 1584}] {crop}"
    pdf._pages.append(
        pdf.add(
            (
                f"<< /Type /Page /Parent {pdf._tree} 0 R {boxes} /Rotate {rotate} "
                f"/Contents {pdf.stream(content)} 0 R "
                f"/Resources {pdf.resources({'Im0': scan})} 0 R >>"
            ).encode()
        )
    )
    return pdf.build()


class TestCroppedPage:
    """What counts is the part of a page that is shown, its CropBox."""

    @pytest.mark.parametrize("rotate", [0, 90, 180, 270])
    @pytest.mark.parametrize("origin", [0, 100])
    def test_scan_that_fills_the_crop_box(self, rotate: int, origin: int) -> None:
        low, left, bottom = origin, origin + 306, origin + 396
        crop = f"/CropBox [{left} {bottom} {left + 612} {bottom + 792}]"
        content = _cropped_scan_after_text(crop, rotate=rotate, origin=low)

        result = _classify(content)

        assert result.classification == SCANNED
        assert result.details["pages_needing_ocr"] == 1

    @pytest.mark.parametrize(
        "crop",
        ["", "/CropBox [2000 2000 2100 2100]"],
        ids=["no-crop-box", "crop-box-off-the-page"],
    )
    def test_without_a_usable_crop_box_the_media_box_counts(self, crop: str) -> None:
        """The picture covers a quarter of the whole sheet: not a scan of it."""
        content = _cropped_scan_after_text(crop)

        result = _classify(content)

        assert result.classification == BORN_DIGITAL


class TestTextWithoutCharacters:
    """Glyphs that cannot be turned into characters cannot be extracted."""

    def test_document_in_such_a_font_needs_ocr(self) -> None:
        result = _classify(measure._unmapped_text([(2000, ""), (2000, "")]))

        assert result.classification == SCANNED
        assert result.details["chars_per_page"] < 100

    def test_one_such_page_among_text_needs_ocr(self) -> None:
        prose = " ".join(measure._prose(_rng(), 1, 100))

        result = _classify(measure._unmapped_text([(0, prose), (2000, "")]))

        assert result.classification == SCANNED

    def test_scarce_text_partly_in_such_a_font_needs_ocr(self) -> None:
        """A heading that cannot be read is all there is."""
        result = _classify(measure._unmapped_text([(20, "")]))

        assert result.classification == SCANNED

    @pytest.mark.parametrize(
        ("glyphs", "plain"),
        [(10, "Total of the order " * 8), (60, "Total of the order " * 8)],
        ids=["a-few-symbols", "fewer-than-the-rest"],
    )
    def test_symbols_beside_readable_text_do_not(self, glyphs: int, plain: str) -> None:
        result = _classify(measure._unmapped_text([(glyphs, plain)]))

        assert result.classification == BORN_DIGITAL

    def test_they_are_not_counted_as_characters(self) -> None:
        content = measure._unmapped_text([(500, "")])

        text = measure_text(io.BytesIO(content), max_pages=10)

        assert text.unmapped_pages == (500,)
        assert text.sampled_chars < 20


class TestBrokenPages:
    """The extra checks never cost a readable document."""

    @staticmethod
    def _broken_page() -> MagicMock:
        page = MagicMock()
        type(page.page_obj).resources = PropertyMock(side_effect=KeyError("broken"))
        type(page.page_obj).mediabox = PropertyMock(side_effect=KeyError("broken"))
        return page

    def test_page_that_cannot_be_searched_is_left_out(self) -> None:
        assert pdf_probe._only_places_objects(self._broken_page()) is False

    def test_text_that_cannot_be_checked_counts_as_visible(self) -> None:
        assert pdf_probe._text_is_hidden(self._broken_page()) is False

    @pytest.mark.parametrize(
        "check", [pdf_probe._only_places_objects, pdf_probe._text_is_hidden]
    )
    def test_running_out_of_memory_is_not_swallowed(self, check) -> None:
        page = MagicMock()
        type(page).page_obj = PropertyMock(side_effect=MemoryError)

        with pytest.raises(MemoryError):
            check(page)

    def test_text_without_a_font_is_not_counted(self) -> None:
        counter = pdf_probe._PaintCounter(MagicMock())
        state = MagicMock(font=None)

        counter.render_string(state, [b"abc"], MagicMock(), MagicMock())

        assert (counter.painted, counter.unpainted) == (0, 0)


def _complained_about(quoted: str) -> bytes:
    """A PDF whose parser warning quotes a value from the page."""
    pdf = measure._Pdf()
    bad = f"({quoted}) w\n".encode()
    pdf.page(bad + measure._text(72, 720, measure._prose(_rng(), 30)))
    return pdf.build()


class TestAcrossProcesses:
    """Uploads are read in a child process, which has to send the facts back."""

    def test_parser_warnings_do_not_quote_the_file(self, tmp_path: Path) -> None:
        """Run apart, so that the fork server inherits the captured output."""
        path = tmp_path / "warns.part"
        path.write_bytes(_complained_about("Salary-of-Jane-Doe"))
        program = (
            "import sys; from pathlib import Path; "
            "from rag_processor.routing.pdf_probe import probe_pdf; "
            "found = probe_pdf(Path(sys.argv[1]), max_pages=10, "
            "timeout_seconds=30, memory_mb=1024); "
            "print(found.total_pages)"
        )

        run = subprocess.run(  # noqa: S603 - fixed command, no user input
            [sys.executable, "-c", program, str(path)],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )

        assert run.stdout.splitlines()[-1] == "1"
        assert "Jane-Doe" not in run.stdout + run.stderr

    def test_picture_pages_cross_the_process_boundary(self, tmp_path: Path) -> None:
        path = tmp_path / "searchable.part"
        path.write_bytes(measure._searchable(_rng(), 1))

        result = probe_pdf(path, max_pages=10, timeout_seconds=30, memory_mb=1024)

        assert [type(page) for page in result.picture_pages] == [PicturePage]
        assert result.picture_pages[0].hidden_text is True
