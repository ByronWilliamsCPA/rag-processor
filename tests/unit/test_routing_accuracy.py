"""Routing accuracy on the generated set, and the script that measures it.

The label of each sample says where it should go. The samples listed in
``KNOWN_FAILURES`` do not get there yet; docs/guides/routing-accuracy.md says
why. A change that breaks any other sample fails here.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from pathlib import Path

import pytest
import structlog

from rag_processor.core.config import settings
from rag_processor.routing.mime import detect_mime_from_bytes
from tests.unit.routing_set import SCRIPT, measure

DOC = Path(__file__).resolve().parents[2] / "docs" / "guides" / "routing-accuracy.md"

KNOWN_FAILURES = {
    "slides with little text: one small photo",
    "slides with little text: a photo on each",
    "slides with little text: own background on each",
    "short documents: under a letterhead banner",
    "picture cover, then text: front and back cover",
    "full-page photo inside: page 3 of 6",
    "full-page photo inside: last of 12",
    "text over a full-page background: poster headline",
    "scan with an invisible OCR layer: text under the image",
    "scan with a digital stamp: signing envelope line",
    "mixed, scans in the middle: one insert twice in 8",
    "mixed, scans in the middle: searchable annex, 2 of 40",
    "mixed, scanned first page: letter before 6 pages",
    "mixed, scanned first page: letter before 1 page",
    "mixed, pictures smaller than the page: receipts after a typed form",
    "mixed, pictures smaller than the page: landscape scan appended",
}


@pytest.fixture(scope="module")
def samples():
    return measure.generate_samples()


@pytest.fixture(scope="module")
def outcomes(samples):
    return measure.score_samples(samples)


class TestAccuracy:
    """The measured rate is a floor."""

    def test_no_sample_fails_that_used_to_pass(self, outcomes) -> None:
        failed = {item.label for item in outcomes if not item.correct}

        assert failed - KNOWN_FAILURES == set()

    def test_known_failures_still_fail(self, outcomes) -> None:
        """A fixed one has to leave the list, so the floor rises with it."""
        failed = {item.label for item in outcomes if not item.correct}

        assert KNOWN_FAILURES - failed == set()

    def test_guide_shows_the_current_result(self, outcomes) -> None:
        match = re.search(
            r"<!-- measured:start -->\n\n(.*?)\n\n<!-- measured:end -->",
            DOC.read_text(encoding="utf-8"),
            re.DOTALL,
        )

        assert match is not None
        assert match.group(1) == measure.format_report(outcomes), (
            "Update the result in docs/guides/routing-accuracy.md with the output of "
            "scripts/measure_routing.py"
        )


class TestSet:
    """The set covers what it says it covers."""

    def test_the_same_code_gives_the_same_files(self, samples) -> None:
        again = measure.generate_samples()

        assert [item.content for item in again] == [item.content for item in samples]

    def test_every_accepted_type_is_in_the_set(self, samples) -> None:
        detected = {
            detect_mime_from_bytes(item.content, f"file{item.suffix}")
            for item in samples
        }

        assert set(settings.allowed_mime_types) - detected == set()

    def test_sample_names_are_unique(self, samples) -> None:
        labels = [f"{item.group}: {item.name}" for item in samples]

        assert len(set(labels)) == len(labels)


class TestSummary:
    """The figures in the report."""

    @staticmethod
    def _outcome(category: str, expected: str, predicted: str, label: str = "row 2"):
        return measure.Outcome(category, "group", label, expected, predicted)

    def test_both_kinds_of_error_are_counted(self) -> None:
        report = measure.format_report(
            [
                self._outcome("", "ocr", "doc_processing"),
                self._outcome("", "doc_processing", "ocr"),
                self._outcome("", "rejected", "ocr"),
                self._outcome("", "ocr", "ocr"),
            ]
        )

        assert "| all files | 1 of 4 (25.0%) |" in report
        assert "- Needed OCR but sent to text extraction: 1" in report
        assert "- Sent to OCR without needing it: 1" in report
        assert "- Other errors: 1" in report

    def test_pdf_totals_come_from_the_pdf_categories(self) -> None:
        summary = measure.summarize(
            [
                self._outcome(measure.BORN_DIGITAL, "doc_processing", "ocr"),
                self._outcome(measure.NEEDS_OCR, "ocr", "ocr"),
                self._outcome(measure.OTHER, "ocr", "ocr"),
            ]
        )

        assert str(summary["all PDFs"]) == "1 of 2 (50.0%)"
        assert str(summary["all files"]) == "2 of 3 (66.7%)"

    def test_an_empty_tally_has_no_rate(self) -> None:
        assert measure.tally([]).rate == 0.0


class TestOwnFiles:
    """Scoring a folder of real files without giving anything away."""

    @staticmethod
    def _labels(folder: Path, *rows: str, header: str = "file,route,group") -> Path:
        path = folder / "labels.csv"
        path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
        return path

    def test_written_samples_score_the_same(
        self, samples, outcomes, tmp_path: Path
    ) -> None:
        """The folder mode and the generated mode route alike."""
        picked = range(0, len(samples), 9)

        measure.write_samples([samples[index] for index in picked], tmp_path)
        scored, skipped = measure.score_folder(tmp_path, tmp_path / "labels.csv")

        assert skipped == []
        assert [item.predicted for item in scored] == [
            outcomes[index].predicted for index in picked
        ]

    def test_files_mode_prints_no_names(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        secret = "jane.doe-salary"
        (tmp_path / f"{secret}.pdf").write_bytes(measure._short_document(["Hello"]))
        (tmp_path / f"{secret}-broken.pdf").write_bytes(b"%PDF-1.4\nnothing")
        (tmp_path / f"{secret}-folder").mkdir()
        labels = self._labels(
            tmp_path,
            f"{secret}.pdf,doc_processing,letters",
            f"{secret}-broken.pdf,ocr,",
            f"{secret}-missing.pdf,ocr,",
            f"{secret}-folder,ocr,",
            f"{secret}.pdf,somewhere,",
            ",ocr,",
        )
        report = tmp_path / "result.json"

        status = measure.main(
            ["--files", str(tmp_path), "--labels", str(labels), "--json", str(report)]
        )

        output = capfd.readouterr()
        assert status == 0
        assert secret not in output.out + output.err
        assert secret not in report.read_text(encoding="utf-8")
        assert "Not scored, row 4: no such file" in output.out
        assert "Not scored, row 5: no such file" in output.out
        assert "Not scored, row 6: route is not one of" in output.out
        assert "Not scored, row 7: no such file" in output.out
        assert "| letters | doc_processing | 1 | 1 | 100% |" in output.out
        assert "| row 3 | ocr | rejected |" in output.out
        failures = json.loads(report.read_text(encoding="utf-8"))["failures"]
        assert failures[0] == {
            "file": "row 3",
            "expected": "ocr",
            "predicted": "rejected",
        }

    def test_command_prints_nothing_quoted_from_a_file(self, tmp_path: Path) -> None:
        """The parser complains about this file and quotes a value from it.

        Run as a command, because the children inherit the real standard error.
        """
        (tmp_path / "a.pdf").write_bytes(
            measure._short_document(["x) Tj (Salary-of-Jane-Doe) w (x"])
        )
        labels = self._labels(tmp_path, "a.pdf,doc_processing,")

        run = subprocess.run(  # noqa: S603 - fixed command, no user input
            [sys.executable, str(SCRIPT), "--files", str(tmp_path), "--labels", labels],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )

        assert "| all files |" in run.stdout
        assert "Jane-Doe" not in run.stdout + run.stderr

    def test_read_error_is_reported_without_its_message(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The message of an OSError quotes the path."""
        (tmp_path / "secret.pdf").write_bytes(b"%PDF-1.4")

        def refuse(source: Path, target: Path) -> None:
            raise PermissionError(13, "Permission denied", str(source))

        monkeypatch.setattr(measure.shutil, "copyfile", refuse)

        scored, skipped = measure.score_folder(
            tmp_path, self._labels(tmp_path, "secret.pdf,ocr,")
        )

        assert scored == []
        assert skipped == ["row 2: cannot be read (PermissionError)"]

    @pytest.mark.parametrize(
        ("content", "message"),
        [
            (None, "cannot be read"),
            (b"\xff\xfe\x00bad", "cannot be read"),
            (b"", "header row"),
            (b"name,route\na.pdf,ocr\n", "header row"),
        ],
        ids=["missing", "not-text", "empty", "wrong-columns"],
    )
    def test_unusable_labels_file(
        self,
        tmp_path: Path,
        capfd: pytest.CaptureFixture[str],
        content: bytes | None,
        message: str,
    ) -> None:
        labels = tmp_path / "jane-labels.csv"
        if content is not None:
            labels.write_bytes(content)

        status = measure.main(["--files", str(tmp_path), "--labels", str(labels)])

        error = capfd.readouterr().err
        assert status == 2
        assert message in error
        assert "jane" not in error

    def test_nothing_to_score(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str]
    ) -> None:
        labels = self._labels(tmp_path, "gone.pdf,ocr,")

        status = measure.main(["--files", str(tmp_path), "--labels", str(labels)])

        assert status == 2
        assert "No file could be scored." in capfd.readouterr().err

    @pytest.mark.parametrize("configured", [True, False])
    def test_logging_is_put_back(
        self, monkeypatch: pytest.MonkeyPatch, samples, configured: bool
    ) -> None:
        """Silencing the run must not silence whatever runs next."""
        monkeypatch.setattr(measure, "generate_samples", lambda: samples[:1])
        original = structlog.get_config()
        was_configured = structlog.is_configured()
        try:
            if configured:
                structlog.configure(cache_logger_on_first_use=False)
            else:
                structlog.reset_defaults()
            before = (logging.root.manager.disable, structlog.get_config())

            measure.main([])

            assert (logging.root.manager.disable, structlog.get_config()) == before
            assert structlog.is_configured() is configured
        finally:
            if was_configured:
                structlog.configure(**original)
            else:
                structlog.reset_defaults()

    def test_files_needs_labels(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit):
            measure.main(["--files", str(tmp_path)])

    def test_write_samples_option(self, tmp_path: Path, monkeypatch, samples) -> None:
        monkeypatch.setattr(measure, "generate_samples", lambda: samples[:2])

        assert measure.main(["--write-samples", str(tmp_path / "out")]) == 0
        assert len(list((tmp_path / "out").iterdir())) == 3

    def test_generated_set_is_the_default(
        self, monkeypatch, capfd: pytest.CaptureFixture[str], samples
    ) -> None:
        monkeypatch.setattr(measure, "generate_samples", lambda: samples[:2])

        assert measure.main([]) == 0
        assert "| all files | 2 of 2 (100.0%) |" in capfd.readouterr().out
