#!/usr/bin/env python
"""Performance benchmark script for RAG Processor.

Times file classification and routing and prints JSON metrics for the
performance regression workflow. It calls the in-process entry point. Uploads go
through ``route_from_path``, which runs the same PDF text measurement in a child
process; the cost of starting that process is not measured here.

Usage:
    uv run python scripts/benchmark.py
    uv run python scripts/benchmark.py --warmup 5 --iterations 50
    uv run python scripts/benchmark.py --output results.json

Output format (JSON):
    {
        "score_ms": 25.1,
        "file_classification_ms": 2.4,
        "file_routing_ms": 2.5,
        "many_page_pdf_ms": 250.3,
        "json_serialization_ms": 4.1,
        "routing_lookup_ms": 0.2,
        "classification_result_creation_ms": 0.6
    }

Each "<benchmark>_ms" value is the fastest sample of that benchmark. Other work on
the machine can only slow a sample down, so the fastest one moves far less between
two runs than a percentile does. "score_ms" is the geometric mean of the gated
benchmarks (file_routing and many_page_pdf) and is the value the workflow
compares: if one of the two paths takes twice as long, the score rises by 41%.
With --output the JSON goes to the file and a table is printed to stdout.

The values stay flat numbers because the comparison step of the workflow
subtracts every key that both runs share.
"""

from __future__ import annotations

import argparse
import gc
import json
import logging
import statistics
import sys
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from rag_processor.models.job import FileClassification
from rag_processor.routing.classifier import ClassificationResult, FileClassifier
from rag_processor.routing.router import FileRouter

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

# The metric the workflow compares. Rename it whenever the gated benchmarks or
# their inputs change, so that a pull request is not compared against a baseline
# that measured something else.
SCORE_KEY = "score_ms"

MANY_PAGE_COUNT = 200
_LINES_PER_PAGE = 15
_SENTENCE = "the quick brown fox jumps over the lazy dog"

# The many-page PDF takes about ten times as long as routing the small files, so
# it gets half the samples.
_HEAVY_DIVISOR = 2
_HEAVY_MIN_SAMPLES = 5

# Operations per sample for work that takes microseconds, so that one sample is
# long enough for the clock to measure.
_MICRO_BATCH = 1000


@dataclass(frozen=True)
class Benchmark:
    """One operation to time.

    Attributes:
        name (str): Benchmark name, used as the prefix of its JSON key.
        func (Callable[[], object]): The work of one sample.
        samples (int): Number of timed samples.
        warmup (int): Number of untimed calls before the first sample.
        gated (bool): Whether the benchmark is part of the score.
    """

    name: str
    func: Callable[[], object]
    samples: int
    warmup: int
    gated: bool = False


# =============================================================================
# Benchmark inputs
# =============================================================================


def create_pdf(pages: int, lines_per_page: int = _LINES_PER_PAGE) -> bytes:
    """Create a born-digital PDF in memory.

    Args:
        pages (int): Number of pages.
        lines_per_page (int): Lines of text on each page.

    Returns:
        bytes: A well-formed PDF with a correct cross-reference table.
    """
    # Objects 1 to 3 are the catalog, the page tree and the font. Each page then
    # takes two objects: the page itself and its content stream.
    page_ids = [4 + 2 * index for index in range(pages)]
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for index, page_id in enumerate(page_ids):
        objects.append(
            (
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                "/Resources << /Font << /F1 3 0 R >> >> "
                f"/Contents {page_id + 1} 0 R >>"
            ).encode()
        )
        stream = "".join(
            f"BT /F1 10 Tf 50 {750 - 14 * line} Td ({index}.{line} {_SENTENCE}) Tj ET\n"
            for line in range(lines_per_page)
        ).encode()
        objects.append(
            f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"endstream"
        )

    document = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(document))
        document += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"

    xref_offset = len(document)
    size = len(objects) + 1
    document += f"xref\n0 {size}\n0000000000 65535 f \n".encode()
    document += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    document += (
        f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n"
    ).encode()
    return bytes(document)


def create_sample_image_content() -> bytes:
    """Create minimal PNG content for benchmarking.

    Returns:
        bytes: A 1x1 white PNG.
    """
    # fromhex ignores the line breaks.
    return bytes.fromhex("""
        89504e470d0a1a0a0000000d494844520000000100000001080200000090
        7753de0000000c4944415408d763f8ffffff0005fe02fea3567638000000
        0049454e44ae426082
    """)


def create_sample_text_content() -> bytes:
    """Create sample text content for benchmarking.

    Returns:
        bytes: Plain text.
    """
    return b"This is a sample text document for benchmarking purposes.\n" * 100


# =============================================================================
# Benchmarks
# =============================================================================


def _expect(actual: FileClassification, expected: FileClassification) -> None:
    """Stop if an input is no longer classified as intended.

    A file that is rejected early is handled very quickly, so a broken input or
    classifier would otherwise be reported as a speed-up.

    Args:
        actual (FileClassification): What the code under test returned.
        expected (FileClassification): What the input is meant to be.

    Raises:
        RuntimeError: If the two differ.
    """
    if actual is not expected:
        msg = f"Benchmark input classified as {actual.value}, not {expected.value}"
        raise RuntimeError(msg)


def build_benchmarks(iterations: int, warmup: int) -> list[Benchmark]:
    """Prepare the inputs and list the operations to time.

    Args:
        iterations (int): Timed samples for each benchmark; the many-page PDF
            gets half of them.
        warmup (int): Untimed calls before the first sample.

    Returns:
        list[Benchmark]: Benchmarks in the order they are reported.
    """
    classifier = FileClassifier()
    router = FileRouter()

    small_files = [
        (create_pdf(1), "test.pdf", FileClassification.BORN_DIGITAL_PDF),
        (create_sample_image_content(), "test.png", FileClassification.IMAGE),
        (create_sample_text_content(), "test.txt", FileClassification.DOCUMENT),
    ]
    many_pages = create_pdf(MANY_PAGE_COUNT)

    for content, filename, expected in small_files:
        result = classifier.classify_from_bytes(content, filename)
        _expect(result.classification, expected)
    _expect(
        router.route_from_bytes(many_pages, "long.pdf").classification,
        FileClassification.BORN_DIGITAL_PDF,
    )

    def classify_small_files() -> None:
        for content, filename, _ in small_files:
            classifier.classify_from_bytes(content, filename)

    def route_small_files() -> None:
        for content, filename, _ in small_files:
            router.route_from_bytes(content, filename)

    payload = {
        "classification": FileClassification.BORN_DIGITAL_PDF.value,
        "confidence": "high",
        "details": {"total_pages": 10, "sampled_chars": 5000, "threshold": 50},
        "metadata": {"filename": "document.pdf", "size_bytes": 102400},
    }
    classifications = list(FileClassification)

    def serialize() -> None:
        for _ in range(_MICRO_BATCH):
            json.dumps(payload)

    def look_up_pipelines() -> None:
        for index in range(_MICRO_BATCH):
            router.get_pipeline_for_classification(
                classifications[index % len(classifications)]
            )

    def create_results() -> None:
        for _ in range(_MICRO_BATCH):
            ClassificationResult(
                classification=FileClassification.BORN_DIGITAL_PDF,
                confidence="high",
                details={"total_pages": 10},
            )

    light = partial(Benchmark, samples=iterations, warmup=warmup)
    heavy_samples = max(
        min(iterations, _HEAVY_MIN_SAMPLES), iterations // _HEAVY_DIVISOR
    )
    return [
        light("file_classification", classify_small_files),
        light("file_routing", route_small_files, gated=True),
        Benchmark(
            "many_page_pdf",
            partial(router.route_from_bytes, many_pages, "long.pdf"),
            samples=heavy_samples,
            warmup=min(warmup, 1),
            gated=True,
        ),
        light("json_serialization", serialize),
        light("routing_lookup", look_up_pipelines),
        light("classification_result_creation", create_results),
    ]


# =============================================================================
# Measurement
# =============================================================================


def measure(
    benchmarks: Sequence[Benchmark],
    clock: Callable[[], float] = time.perf_counter,
) -> dict[str, list[float]]:
    """Time the benchmarks, spreading the samples of each over the whole run.

    The samples are taken in rounds. A short burst of other work on the machine
    then spoils a few samples of several benchmarks, not every sample of one.

    Args:
        benchmarks (Sequence[Benchmark]): What to time.
        clock (Callable[[], float]): Returns the time in seconds.

    Returns:
        dict[str, list[float]]: Sample durations in milliseconds by name.
    """
    for benchmark in benchmarks:
        for _ in range(benchmark.warmup):
            benchmark.func()

    rounds = min(benchmark.samples for benchmark in benchmarks)
    timings: dict[str, list[float]] = {benchmark.name: [] for benchmark in benchmarks}
    for index in range(rounds):
        for benchmark in benchmarks:
            share = (
                benchmark.samples * (index + 1) // rounds
                - benchmark.samples * index // rounds
            )
            # A collection in the middle of a sample would be timed as part of it.
            gc.collect()
            gc.disable()
            try:
                for _ in range(share):
                    start = clock()
                    benchmark.func()
                    timings[benchmark.name].append((clock() - start) * 1000)
            finally:
                gc.enable()
    return timings


def summarize(
    benchmarks: Sequence[Benchmark],
    timings: dict[str, list[float]],
) -> dict[str, float]:
    """Reduce the samples to the reported metrics.

    Args:
        benchmarks (Sequence[Benchmark]): What was timed.
        timings (dict[str, list[float]]): Sample durations in milliseconds.

    Returns:
        dict[str, float]: The score and the fastest sample of each benchmark.
    """
    best = {benchmark.name: min(timings[benchmark.name]) for benchmark in benchmarks}
    score = statistics.geometric_mean(
        best[benchmark.name] for benchmark in benchmarks if benchmark.gated
    )
    return {
        SCORE_KEY: round(score, 6),
        **{f"{name}_ms": round(value, 6) for name, value in best.items()},
    }


def format_table(
    benchmarks: Sequence[Benchmark],
    timings: dict[str, list[float]],
    results: dict[str, float],
) -> str:
    """Render the per-benchmark results for the job log.

    Args:
        benchmarks (Sequence[Benchmark]): What was timed.
        timings (dict[str, list[float]]): Sample durations in milliseconds.
        results (dict[str, float]): Metrics from :func:`summarize`.

    Returns:
        str: One line for each benchmark, then the score.
    """
    lines = [
        f"{'benchmark':<32}{'gated':<7}{'samples':>8}{'best ms':>12}{'median ms':>12}"
    ]
    for benchmark in benchmarks:
        samples = timings[benchmark.name]
        label = f"{benchmark.name:<32}{'yes' if benchmark.gated else 'no':<7}"
        median = statistics.median(samples)
        lines.append(f"{label}{len(samples):>8}{min(samples):>12.3f}{median:>12.3f}")
    lines.append(f"{SCORE_KEY}: {results[SCORE_KEY]:.3f}")
    return "\n".join(lines)


# =============================================================================
# Main Entry Point
# =============================================================================


def _silence_logging() -> None:
    """Keep log lines out of the output, which the workflow parses as JSON."""
    logging.disable(logging.CRITICAL)
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL),
    )


class _Arguments(argparse.Namespace):
    """Parsed command line, with the value used when an option is not given."""

    iterations: int = 50
    warmup: int = 5
    output: Path | None = None
    pretty: bool = False


def _positive_int(value: str) -> int:
    """Parse a command line count.

    Args:
        value (str): Argument as typed.

    Returns:
        int: The number.

    Raises:
        argparse.ArgumentTypeError: If the number is below one.
    """
    number = int(value)
    if number < 1:
        msg = "must be at least 1"
        raise argparse.ArgumentTypeError(msg)
    return number


def main(argv: Sequence[str] | None = None) -> int:
    """Run the benchmarks and write the results.

    Args:
        argv (Sequence[str] | None): Arguments, or None to read the command line.

    Returns:
        int: Exit code, 0 for success.
    """
    parser = argparse.ArgumentParser(
        description="Run performance benchmarks for RAG Processor",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    # The workflow reads the help text to find out which of these are supported.
    parser.add_argument(
        "--iterations",
        "-n",
        type=_positive_int,
        help=f"Timed samples per benchmark (default: {_Arguments.iterations})",
    )
    parser.add_argument(
        "--warmup",
        "-w",
        type=int,
        help=f"Untimed calls before the first sample (default: {_Arguments.warmup})",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        help="Write the JSON here and print a table to stdout",
    )
    parser.add_argument(
        "--pretty",
        "-p",
        action="store_true",
        help="Pretty-print the JSON",
    )
    args = parser.parse_args(argv, namespace=_Arguments())

    _silence_logging()
    benchmarks = build_benchmarks(args.iterations, args.warmup)
    timings = measure(benchmarks)
    results = summarize(benchmarks, timings)
    document = json.dumps(results, indent=2 if args.pretty else None)

    if args.output is None:
        print(document)
    else:
        args.output.write_text(document + "\n", encoding="utf-8")
        print(format_table(benchmarks, timings, results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
