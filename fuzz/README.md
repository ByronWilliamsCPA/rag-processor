# Fuzzing Tests

This directory contains fuzzing harnesses for continuous security testing using [Atheris](https://github.com/google/atheris) and [ClusterFuzzLite](https://google.github.io/clusterfuzzlite/).

## Overview

Fuzzing is an automated testing technique that feeds random or mutated data into your code to discover crashes, hangs, and security vulnerabilities. This project uses:

- **Atheris**: Python fuzzing engine built on libFuzzer
- **ClusterFuzzLite**: Continuous fuzzing integration for GitHub Actions

## Fuzz Harnesses

### `fuzz_file_classifier.py`

Tests the `FileClassifier.classify_from_bytes()` method for PDF classification:

- Malformed PDF headers
- Corrupted PDF streams
- Invalid page structures
- Empty and edge-case inputs
- Memory-safety issues in PDF parsing

### `fuzz_file_detector.py`

Tests the `FileTypeDetector.detect_from_bytes()` method for MIME type detection:

- Magic byte parsing with random data
- Edge cases in file type detection
- MIME type detection resilience
- Filename hint handling

### `fuzz_jwt_validation.py`

Tests JWT token parsing and header extraction:

- Malformed JWT tokens
- Invalid Base64 encoding
- UTF-8 decoding edge cases
- Header parsing vulnerabilities

### `fuzz_media_duration.py`

Tests `measure_duration()`, which reads the length of a recording from the headers of WAV, FLAC,
MP3, Ogg, MP4 and WebM files. Any exception is a finding: the function answers with seconds or None.

## Running Locally

### Prerequisites

```bash
# Install fuzzing dependencies
uv sync --all-extras
uv pip install atheris
```

### Execute Fuzzers

Run each fuzzer for 60 seconds:

```bash
# File classifier fuzzer
uv run python fuzz/fuzz_file_classifier.py -max_total_time=60

# File type detector fuzzer
uv run python fuzz/fuzz_file_detector.py -max_total_time=60

# JWT validation fuzzer
uv run python fuzz/fuzz_jwt_validation.py -max_total_time=60

# Recording length fuzzer; seed it with a folder of real recordings if you have one
uv run python fuzz/fuzz_media_duration.py corpus/ -max_total_time=60
```

For longer fuzzing sessions:

```bash
# Run for 10 minutes
uv run python fuzz/fuzz_file_classifier.py -max_total_time=600

# Run with specific seed for reproducibility
uv run python fuzz/fuzz_file_detector.py -seed=12345
```

## CI/CD Integration

> **Status (2026-05-24)**: The `.github/workflows/cifuzzy.yml` ClusterFuzzLite
> workflow was removed because it contained an unrendered cookiecutter literal.
> Fuzz harnesses in this directory are not currently executed by CI. Run them
> manually before merge for security-sensitive changes.

```bash
uv run python fuzz/fuzz_jwt_validation.py -runs=10000
uv run python fuzz/fuzz_file_classifier.py -runs=10000
uv run python fuzz/fuzz_file_detector.py -runs=10000
uv run python fuzz/fuzz_media_duration.py -runs=10000
```
>
A replacement workflow is tracked in the project backlog. Until then, the
`atheris` dev dependency is retained for local execution.

## Writing New Fuzzers

Create a new fuzzer by following this template:

```python
#!/usr/bin/env python
"""Fuzzing harness for [component name]."""

import sys
import atheris

with atheris.instrument_imports():
    from rag_processor import your_function


def TestOneInput(data: bytes) -> None:
    """Fuzz test [component] with arbitrary byte sequences.

    Args:
        data: Random byte sequence from fuzzer.
    """
    if len(data) < MIN_SIZE:
        return

    try:
        # Test your function
        your_function(data)
    except ExpectedException:
        # Expected exceptions are OK
        pass
    except Exception:
        # Catch-all to prevent crashes
        pass


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
```

## Common Fuzzing Targets

Good candidates for fuzzing:

- ✅ Input parsers (JSON, XML, CSV, etc.)
- ✅ Data validators and sanitizers
- ✅ File format handlers
- ✅ Network protocol implementations
- ✅ Cryptographic functions
- ✅ Regular expression matchers

## Troubleshooting

### Atheris Installation Issues

If Atheris fails to install:

```bash
# Ensure you have a C++ compiler
sudo apt-get install build-essential  # Ubuntu/Debian
brew install gcc  # macOS

# Install with pip
pip install atheris
```

### Python Version Compatibility

**Note**: Atheris currently works best with Python 3.11. If your project uses Python 3.12+, you may need to:

1. Use Python 3.11 specifically for fuzzing:

   ```bash
   python3.11 -m venv fuzz-env
   source fuzz-env/bin/activate
   pip install atheris
   ```

2. CI/CD uses Python 3.11 for fuzzing even if main project uses 3.12+

## Resources

- [Atheris Documentation](https://github.com/google/atheris)
- [ClusterFuzzLite Guide](https://google.github.io/clusterfuzzlite/)
- [Fuzzing Best Practices](https://google.github.io/oss-fuzz/getting-started/new-project-guide/)
- [libFuzzer Tutorial](https://llvm.org/docs/LibFuzzer.html)

## Security

If fuzzing discovers a security vulnerability:

1. **DO NOT** commit crash samples to the repository
2. Report to <byron@williamscpa.dev>
3. See [Security Policy](https://github.com/ByronWilliamsCPA/.github/blob/main/SECURITY.md)
