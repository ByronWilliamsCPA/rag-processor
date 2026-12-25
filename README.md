# RAG Processor

## Quality & Security

[![OpenSSF Scorecard](https://api.securityscorecards.dev/projects/github.com/ByronWilliamsCPA/rag-processor/badge)](https://securityscorecards.dev/viewer/?uri=github.com/ByronWilliamsCPA/rag-processor)
[![codecov](https://codecov.io/gh/ByronWilliamsCPA/rag-processor/graph/badge.svg)](https://codecov.io/gh/ByronWilliamsCPA/rag-processor)
[![Quality Gate Status](https://sonarcloud.io/api/project_badges/measure?project=ByronWilliamsCPA_rag-processor&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=ByronWilliamsCPA_rag-processor)
[![Security Rating](https://sonarcloud.io/api/project_badges/measure?project=ByronWilliamsCPA_rag-processor&metric=security_rating)](https://sonarcloud.io/summary/new_code?id=ByronWilliamsCPA_rag-processor)
[![Maintainability Rating](https://sonarcloud.io/api/project_badges/measure?project=ByronWilliamsCPA_rag-processor&metric=sqale_rating)](https://sonarcloud.io/summary/new_code?id=ByronWilliamsCPA_rag-processor)
[![REUSE Compliance](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/reuse.yml/badge.svg)](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/reuse.yml)

## CI/CD Status

[![CI Pipeline](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/ci.yml?query=branch%3Amain)
[![Security Analysis](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/security-analysis.yml/badge.svg?branch=main)](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/security-analysis.yml?query=branch%3Amain)
[![Documentation](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/docs.yml/badge.svg?branch=main)](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/docs.yml?query=branch%3Amain)
[![SBOM & Security Scan](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/sbom.yml/badge.svg?branch=main)](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/sbom.yml?query=branch%3Amain)
[![PR Validation](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/pr-validation.yml/badge.svg)](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/pr-validation.yml)
[![Release](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/release.yml/badge.svg)](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/release.yml)
[![PyPI Publish](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/publish-pypi.yml/badge.svg)](https://github.com/ByronWilliamsCPA/rag-processor/actions/workflows/publish-pypi.yml)

## Project Info

[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Code style: Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Contributor Covenant](https://img.shields.io/badge/Contributor%20Covenant-2.1-4baaaa.svg)](https://github.com/ByronWilliamsCPA/.github/blob/main/CODE_OF_CONDUCT.md)

| | |
|---|---|
| **Author** | Byron Williams |
| **Created** | 2025-12-04 |
| **Repository** | [ByronWilliamsCPA/rag-processor](https://github.com/ByronWilliamsCPA/rag-processor) |

---

## Overview

Ingest gateway for the Foundry RAG pipeline: a FastAPI service with a React upload and status UI that accepts files,
classifies them, decides which pipeline each belongs to, hands them to that service, and tracks job status. See the
[Level 1 architecture](docs/architecture/diagrams/level-1/index.md).

This project provides:

- Authenticated multi-file upload, file-type detection, and routing (FastAPI, Cloudflare Access)
- Redis and RQ job queue with batch status over REST and WebSocket
- Production-ready code with comprehensive testing
- Well-documented API and architecture
- Security-first development practices

## Where this fits in the Foundry pipeline

**Ingest** is the pipeline's front door and its only user-facing service. It accepts uploads, checks file types, records a pipeline selection, and reports job status. Scanned PDFs and images select OCR, born-digital PDFs and documents select DOC_PROCESSING, audio and video select TRANSCRIPTION, and unknown classifications select NONE.

In the target pipeline, Ingest hands off to Prepare-Doc or Prepare-Audio, then Unify, then Chunk, and the pipeline ends
at chunks. The worker sends files to Prepare-Doc or Prepare-Audio and stores what they return; this service does not
invoke Unify or Chunk. Embedding,
vector storage, and search belong to the application that consumes the chunks, not to the pipeline. See
[Pipeline Level 0 architecture](docs/architecture/pipeline-level-0.md) for the full picture.

## Features

- Multi-file ingest endpoint (`POST /api/v1/ingest`) with MIME and magic-byte file type checks and size limits
- Scanned vs born-digital PDF classification and a routing decision per file
- Batch list, batch and job status over REST (`GET /api/v1/batch`, `GET /api/v1/batch/{batch_id}`,
  `GET /api/v1/batch/job/{job_id}`), result downloads, and retry of failed jobs
- WebSocket progress events (`/ws/batch/{batch_id}`)
- Redis and RQ job queue, off by default (`RAG_PROCESSOR_ENQUEUE_ENABLED`)
- Cloudflare Access JWT authentication
- React upload and status UI

Set `PREPARE_DOC_URL` and `PREPARE_AUDIO_URL` to reach the downstream services; without them jobs fail with
`pipeline_not_configured`. See the [configuration guide](docs/guides/configuration.md#downstream-services).

## Quick Start

### Prerequisites

- Python 3.11 to 3.14 (`requires-python` in `pyproject.toml`; CI and badges use 3.12)
- [UV](https://docs.astral.sh/uv/) for dependency management

**Install UV**:

```bash
# macOS and Linux
curl -LsSf https://astral.sh/uv/install.sh | sh

# Windows
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"

# Or with pip/pipx
pip install uv
# or
pipx install uv
```

### Installation

```bash
# Clone repository
git clone https://github.com/ByronWilliamsCPA/rag-processor.git
cd rag-processor

# Install dependencies (includes dev tools - REQUIRED for development)
uv sync --all-extras

# Setup pre-commit hooks (required)
uv run pre-commit install
```

### Basic Usage

The service is used through its HTTP API, not as an importable library. Start the stack as described below, then
upload files with `POST /api/v1/ingest` or through the React UI. Interactive API docs are served by FastAPI at `/docs`.

## Local Development with Docker

The full stack runs with Docker Compose, including the FastAPI gateway, React frontend, Redis, and RQ worker.

### Docker Prerequisites

- Docker and Docker Compose
- Node.js 22.18+ and npm (for frontend development without Docker)

### Quick Start (Docker)

```bash
# 1. Clone and enter the project
git clone https://github.com/ByronWilliamsCPA/rag-processor.git
cd rag-processor

# 2. Copy environment template (every value has a default, so this step is optional)
cp .env.example .env

# 3. Start all services
docker compose up -d

# 4. Check service status
docker compose ps
```

### Services

| Service | URL | Description |
|---------|-----|-------------|
| Gateway (FastAPI) | <http://localhost:8000> | API server with health endpoints |
| Frontend (React) | <http://localhost:3000> | React UI with hot reload |
| API Docs | <http://localhost:8000/docs> | Swagger UI |
| Redis | localhost:6379 | Job queue and job state |

### Verify Services

```bash
# Check gateway health
curl http://localhost:8000/health/live
# Expected: {"status":"ok","uptime_seconds":...}

# Check Redis. The password is REDIS_PASSWORD from .env; without a .env file it is redispassword
docker compose exec redis redis-cli -a change-me-strong-password ping
# Expected: PONG

# View worker logs
docker compose logs -f worker
# Expected: "Listening on high, default, low"
```

### Development Workflow

**Backend Development (with hot reload):**

```bash
# Option 1: Run in Docker (uses mounted source)
docker compose up app

# Option 2: Run locally (faster iteration)
uv sync --all-extras
export RAG_PROCESSOR_CLOUDFLARE_ENABLED=false RAG_PROCESSOR_UPLOAD_DIR=output/uploads
uv run uvicorn rag_processor.main:app --reload --port 8000
```

Authentication is on by default: without `RAG_PROCESSOR_CLOUDFLARE_ENABLED=false` the API does not start unless the
Cloudflare team domain and audience tag are set. Run this way, the API validates and stores uploads but does not queue
them, and it starts without Redis after a few seconds of retries. The settings can also go in `.env`; see the
[configuration guide](docs/guides/configuration.md).

**Frontend Development (with hot reload):**

```bash
# Option 1: Run in Docker
docker compose up frontend

# Option 2: Run locally (faster iteration)
cd frontend
npm ci
npm run dev
```

### Common Tasks

```bash
# View logs for all services
docker compose logs -f

# Restart a specific service
docker compose restart app

# Stop all services
docker compose down

# Stop and remove volumes (clean slate)
docker compose down -v

# Rebuild after dependency changes
docker compose up -d --build

# Check that an image really starts and processes a job
docker build -t rag_processor:smoke . && scripts/smoke_test_container.sh rag_processor:smoke
```

### Production

The development stack runs without authentication and listens on `127.0.0.1` only. The production override turns
Cloudflare Access on, publishes only the frontend, and stops with an error if a required value is missing:

```bash
export REDIS_PASSWORD=... CLOUDFLARE_TEAM_DOMAIN=... CLOUDFLARE_AUDIENCE_TAG=...
export APP_VERSION=$(git describe --tags --match 'v*')
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
```

Releases are tags only, so the image is told its version through `APP_VERSION`. Without it the service reports
the placeholder `0.0.0.dev0`.

### Troubleshooting

| Issue | Solution |
|-------|----------|
| Port 8000 in use | Change `APP_PORT` in `.env` |
| Port 3000 in use | Change `FRONTEND_PORT` in `.env` |
| Redis connection refused | Ensure Redis container is healthy: `docker compose ps` |

## Frontend Development

The frontend is a React + TypeScript application built with Vite.

### Quick Start

```bash
cd frontend
npm ci
npm run dev
```

Frontend runs at <http://localhost:3000> with hot reload.

### Available Scripts

| Command | Description |
|---------|-------------|
| `npm run dev` | Start dev server with HMR |
| `npm run build` | Build for production |
| `npm run test` | Run tests in watch mode |
| `npm run lint` | Lint code |
| `npm run typecheck` | Run TypeScript type checking |
| `npm run generate-client` | Generate API client from OpenAPI |

### API Client Generation

Generate a type-safe TypeScript client from the FastAPI OpenAPI schema:

```bash
# Start the backend first, as described in Development Workflow, then in another terminal:
cd frontend
npm run generate-client
```

This creates typed API functions in `frontend/src/client/`.

`docs/api/openapi.json` is a copy of the same schema. After changing a route or model, update it with
`uv run python scripts/export_openapi.py`; a unit test fails while it is out of date.

### Docker

```bash
# Development (with hot reload)
docker compose up frontend

# Production image (nginx serving the built files)
docker build --target production -t rag_processor-frontend ./frontend
```

## Supply Chain Security

This project implements enterprise-grade supply chain security with a multi-tier package index strategy and centralized secrets management.

### Security Architecture

```text
┌─────────────────────────────────────────────────────────────────┐
│                    Package Index Priority                        │
├─────────────────────────────────────────────────────────────────┤
│  1. Google Assured OSS (SLSA Level 3) - Third-party packages    │
│  2. Internal Artifact Registry - Organization packages           │
│  3. PyPI (fallback) - Packages not in tier 1 or 2               │
└─────────────────────────────────────────────────────────────────┘
```

### Quick Start

```bash
# Run the setup script
./scripts/setup-supply-chain.sh

# Or manually configure
gcloud auth login
gcloud auth application-default login
pip install keyrings.google-artifactregistry-auth
```

### Package Indexes

| Index | SLSA Level | Purpose | Default |
|-------|------------|---------|---------|
| PyPI | - | Standard packages | Yes (default) |
| Google Assured OSS | 3 | Verified third-party packages | Opt-in |
| Internal Registry | 2+ | Organization-maintained packages | Opt-in |

**How It Works:**

By default, all packages resolve from PyPI. After configuring GCP authentication, you can opt-in specific packages to use Assured OSS by uncommenting entries in `pyproject.toml`:

```toml
[tool.uv.sources]
numpy = { index = "assured-oss" }
pandas = { index = "assured-oss" }
requests = { index = "assured-oss" }
```

**Why This Matters:**

- **SLSA Level 3**: Build integrity, provenance, and tamper-proof artifacts
- **Supply Chain Protection**: Reduced risk of dependency confusion attacks
- **Compliance**: Meets enterprise security and audit requirements
- **Graceful Fallback**: Works without authentication, opt-in when ready

### Secrets Management with Infisical

Local secrets can be managed with [Infisical](https://infisical.com/).

**Local Development:**

```bash
# Login to Infisical
infisical login

# Initialize project connection
infisical init

# Run commands with secrets injected
infisical run --env=dev -- uv run uvicorn rag_processor.main:app

# Or export secrets to local file
infisical export --env=dev > .env
```

**CI/CD:** the workflows read their tokens from GitHub Actions secrets. Only the SBOM workflow uses Infisical, with the
`INFISICAL_CLIENT_ID` and `INFISICAL_CLIENT_SECRET` secrets.

### SBOM and Dependency Scanning

```bash
# Generate a Software Bill of Materials (SBOM) locally
uv run cyclonedx-py environment -o sbom.json

# Check the installed packages for known vulnerabilities
uv run pip-audit
```

pip-audit does not read `[tool.pip-audit]` in `pyproject.toml`, so it also reports the documented exceptions in
[docs/known-vulnerabilities.md](docs/known-vulnerabilities.md). CI passes each of them as `--ignore-vuln`.

In CI, `.github/workflows/sbom.yml` generates a CycloneDX SBOM and scans it for known vulnerabilities. It runs when
`pyproject.toml` or `uv.lock` changes and once a week.

### Setup Instructions

1. **Run the setup script** (recommended):

   ```bash
   ./scripts/setup-supply-chain.sh
   ```

2. **Or configure manually**:

   **Google Cloud Authentication:**

   ```bash
   gcloud auth login
   gcloud auth application-default login
   pip install keyrings.google-artifactregistry-auth
   ```

   **Infisical Setup:**

   ```bash
   # Install Infisical CLI
   # macOS
   brew install infisical/get-cli/infisical

   # Linux
   curl -1sLf 'https://dl.cloudsmith.io/public/infisical/infisical-cli/setup.deb.sh' | sudo -E bash
   sudo apt-get install infisical

   # Connect to project
   infisical login
   infisical init
   ```

3. **Configure CI/CD secrets in the GitHub repository settings:**

   - `INFISICAL_CLIENT_ID` and `INFISICAL_CLIENT_SECRET`: used by the SBOM workflow
   - `CODECOV_TOKEN`: Codecov upload token (if using Codecov)
   - `SONAR_TOKEN`: SonarCloud token (if using SonarCloud)

### Required GCP Permissions

| Role | Purpose |
|------|---------|
| `roles/artifactregistry.reader` | Read from Assured OSS and internal registry |
| `roles/artifactregistry.writer` | Publish to internal registry (CI only) |

### Troubleshooting

**Q: Packages not found in Assured OSS?**

- UV automatically falls back to PyPI - no action needed
- Check available packages: [Assured OSS Supported Packages](https://cloud.google.com/assured-open-source-software/docs/supported-packages)

**Q: Authentication errors with Artifact Registry?**

- Run `gcloud auth application-default login` to refresh credentials
- Verify service account has `Artifact Registry Reader` role
- Check keyring is installed: `pip install keyrings.google-artifactregistry-auth`

**Q: Infisical connection issues?**

- Verify `.infisical.json` has correct `workspaceId`
- Check your Infisical organization permissions
- For CI: Ensure `INFISICAL_CLIENT_ID` and `INFISICAL_CLIENT_SECRET` are set

**Q: How to verify supply chain setup?**

```bash
# Test package index access
./scripts/setup-supply-chain.sh  # Re-run to verify all checks pass
```

## Development

### Setup Development Environment

```bash
# Install all dependencies including dev tools
uv sync --all-extras

# Setup pre-commit hooks
uv run pre-commit install

# Install Qlty CLI for unified code quality checks
curl https://qlty.sh | bash

# Run tests (also writes a coverage report to htmlcov/)
uv run pytest

# Run all quality checks (using Qlty)
qlty check

# Or use pre-commit
uv run pre-commit run --all-files
```

### Code Quality Standards

All code must meet these requirements:

- **Formatting**: Ruff (88 char limit)
- **Linting**: Ruff with PyStrict-aligned rules (see below)
- **Type Checking**: BasedPyright strict mode
- **Testing**: Pytest with 80%+ coverage
- **Security**: Bandit + dependency scanning
- **Documentation**: Docstrings on all public APIs

**Unified Quality Tool**: This project uses [Qlty](https://qlty.sh) to consolidate all quality checks into a single fast tool. See [`.qlty/qlty.toml`](.qlty/qlty.toml) for configuration.

### PyStrict-Aligned Ruff Configuration

This project uses **PyStrict-aligned Ruff rules** for stricter code quality enforcement beyond standard Python linting:

| Rule | Category | Purpose |
|------|----------|---------|
| **BLE** | Blind except | Prevent bare `except:` clauses |
| **EM** | Error messages | Enforce descriptive error messages |
| **SLF** | Private access | Prevent access to private members |
| **INP** | Implicit packages | Require explicit `__init__.py` |
| **ISC** | Implicit concatenation | Prevent implicit string concatenation |
| **PGH** | Pygrep hooks | Advanced pattern-based checks |
| **RSE** | Raise statement | Proper exception raising |
| **TID** | Tidy imports | Clean import organization |
| **YTT** | sys.version | Safe version checking |
| **FA** | Future annotations | Modern annotation syntax |
| **T10** | Debugger | No debugger statements in production |
| **G** | Logging format | Safe logging string formatting |

These rules catch bugs that standard linting misses and enforce production-quality code patterns.

### Claude Code Configuration

`CLAUDE.md` holds the project guidelines. `.claude/` holds project commands, skills, agents and context files:

```text
.claude/
├── agents/            # Specialized agents
├── commands/          # Slash commands
├── context/           # Python and testing conventions
└── skills/            # Reusable skills
```

### Running Tests

```bash
# Run all tests
uv run pytest -v

# Run a specific test file (--no-cov skips the coverage table)
uv run pytest tests/unit/test_routing.py -v --no-cov

# Run only unit or only integration tests
uv run pytest -m unit
uv run pytest -m integration

# Run everything with the coverage floor that CI enforces
uv run pytest --cov-fail-under=80

# Run tests in parallel
uv run pytest -n auto
```

### Quality Checks with Qlty

**Recommended**: Use Qlty CLI for unified code quality checks.

```bash
# Run all quality checks (fast!)
qlty check

# Run checks on only changed files (fastest)
qlty check --filter=diff

# Run specific plugins only
qlty check --filter=ruff --filter=basedpyright

# Auto-format code
qlty fmt

# View current configuration
qlty config show
```

**Qlty runs these tools in a single pass:**

- Ruff (linting and formatting)
- BasedPyright (type checking)
- Bandit (security scanning)
- Code smells: complexity, nesting, duplication

Secret detection (TruffleHog), YAML, workflow and docstring checks run as pre-commit hooks instead; see
[`.pre-commit-config.yaml`](.pre-commit-config.yaml).

### Individual Tool Commands (if needed)

```bash
# Format code
uv run ruff format src tests

# Lint and auto-fix
uv run ruff check --fix src tests

# Type checking
uv run basedpyright src

# Security scanning
uv run bandit -c pyproject.toml -r src

# Dependency vulnerabilities (also lists the documented exceptions, see above)
uv run pip-audit

# Unused code (CI also fails on unused functions and classes; see [tool.vulture])
uv run vulture
```

## Project Structure

```text
rag-processor/
├── src/rag_processor/     # Main package (api, auth, core, middleware, models, queue, routing, utils, websocket)
├── frontend/              # React + TypeScript upload and status UI (Vite)
├── config/                # Pipeline endpoint configuration
├── tests/                 # Unit and integration tests
├── docs/                  # Documentation (architecture, ADRs, planning, guides)
├── pyproject.toml         # Dependencies & tool config
├── CONTRIBUTING.md        # Contribution guidelines
└── LICENSE                # License
```

## Documentation

- **[CONTRIBUTING.md](CONTRIBUTING.md)**: How to contribute to the project
- **[docs/ADRs/README.md](docs/ADRs/README.md)**: Architecture Decision Records documentation
- **[docs/planning/project-plan-template.md](docs/planning/project-plan-template.md)**: Project planning guide

### Writing Documentation

- Use Markdown for all documentation
- Include code examples for clarity
- Update README.md when adding major features
- Maintain architecture documentation (see [docs/ADRs/](docs/ADRs/))

## Testing

### Testing Policy

All new functionality must include tests:

- **Unit tests**: Test individual functions/classes
- **Integration tests**: Test component interactions
- **Coverage**: Maintain 80%+ coverage over the full suite (enforced in CI)
- **Markers**: `unit` and `integration` are applied by directory, so do not add them by hand

See [Running Tests](#running-tests) for the commands and [docs/development/testing.md](docs/development/testing.md) for
details.

## Security

### Security-First Development

- Validate all inputs
- Use secure defaults
- Scan dependencies regularly
- Report vulnerabilities responsibly

### Reporting Security Issues

Please report security vulnerabilities to <byron@williamscpa.dev> rather than using the public issue tracker.

See the [ByronWilliamsCPA Security Policy](https://github.com/ByronWilliamsCPA/.github/blob/main/SECURITY.md) for complete disclosure policy and response timelines.

## Contributing

Contributions are welcome! Please see [CONTRIBUTING.md](CONTRIBUTING.md) for:

- Development setup
- Code quality standards
- Testing requirements
- Git workflow and commit conventions
- Pull request process

### Quick Checklist Before Submitting PR

- [ ] Code follows style guide (Ruff format + lint)
- [ ] All tests pass with 80%+ coverage
- [ ] BasedPyright type checking passes
- [ ] Docstrings added for new public APIs
- [ ] CHANGELOG.md updated (if significant change)
- [ ] Commits follow conventional commit format

## Versioning

This project uses [Semantic Versioning](https://semver.org/):

- **MAJOR** version: Incompatible API changes
- **MINOR** version: Backwards-compatible functionality additions
- **PATCH** version: Backwards-compatible bug fixes

The current release is the newest entry on the
[releases page](https://github.com/ByronWilliamsCPA/rag-processor/releases).

### Automated Releases with Semantic Release

This project uses [python-semantic-release](https://python-semantic-release.readthedocs.io/) for automated versioning based on [Conventional Commits](https://www.conventionalcommits.org/).

**How it works:**

1. **Commit messages determine version bumps:**
   - `fix:` commits trigger a **PATCH** release (1.0.0 → 1.0.1)
   - `feat:` commits trigger a **MINOR** release (1.0.0 → 1.1.0)
   - `BREAKING CHANGE:` in commit body or `!` after type triggers **MAJOR** release (1.0.0 → 2.0.0). While the version is
     0.x, a breaking change raises the minor number instead.

2. **After CI succeeds on main**, `.github/workflows/release.yml` reads the commits since the last release and creates
   the Git tag and GitHub release.

Releases do not write back to the repository: the version in `pyproject.toml` and `CHANGELOG.md` stay as they are.
Publishing to PyPI is off.

**Commit message examples:**

```bash
# Patch release (bug fix)
git commit -m "fix: resolve null pointer in data parser"

# Minor release (new feature)
git commit -m "feat: add CSV export functionality"

# Major release (breaking change)
git commit -m "feat!: redesign API for better ergonomics

BREAKING CHANGE: API has been redesigned for improved usability.
See migration guide in docs/migration/v2.0.0.md"
```

**Configuration:** See `[tool.semantic_release]` in `pyproject.toml` for settings.

## Template Maintenance

This project was generated from a cookiecutter template and is managed with cruft.

### Updating from Template

To sync with the latest template changes:

```bash
# Preview changes first
cruft diff

# Apply updates (recommended: use the wrapper script)
./scripts/cruft-update.sh

# Or use cruft directly (requires manual cleanup)
cruft update
python scripts/cleanup_conditional_files.py
```

### Important: Cruft Update Limitations

**Cruft only syncs file contents** - it does NOT re-run post-generation hooks that clean up conditional files.

When you change feature flags in `.cruft.json` (e.g., disabling `include_api_framework`), the corresponding files are NOT automatically removed. You must run the cleanup script:

```bash
# Check for orphaned files
python scripts/check_orphaned_files.py

# Remove orphaned files
python scripts/cleanup_conditional_files.py

# Or preview what would be removed
python scripts/cleanup_conditional_files.py --dry-run
```

### Conditional Files

Files that may need cleanup when features are disabled:

| Feature | Files to Remove |
|---------|-----------------|
| `include_api_framework: no` | `src/*/api/`, `src/*/middleware/` |
| `include_sentry: no` | `src/*/core/sentry.py` |
| `include_background_jobs: no` | `src/*/jobs/` |
| `include_docker: no` | `Dockerfile`, `docker-compose*.yml` |
| `use_mkdocs: no` | `mkdocs.yml`, `docs/` |

CI does not check for orphaned files, so run the script after every template update.

## License

MIT License - see [LICENSE](LICENSE) for details.

## Support

- **Issues**: [GitHub Issues](https://github.com/ByronWilliamsCPA/rag-processor/issues)
- **Discussions**: [GitHub Discussions](https://github.com/ByronWilliamsCPA/rag-processor/discussions)
- **Email**: <byron@williamscpa.dev>

## Acknowledgments

Thank you to all contributors and the open-source community!

---

**Maintained by [Byron Williams](https://github.com/ByronWilliamsCPA)**
