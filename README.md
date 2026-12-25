# RAG Processor

## Quality & Security

[![OpenSSF Scorecard](https://api.securityscorecards.dev/projects/github.com/ByronWilliamsCPA/rag_processor/badge)](https://securityscorecards.dev/viewer/?uri=github.com/ByronWilliamsCPA/rag_processor)
[![codecov](https://codecov.io/gh/ByronWilliamsCPA/rag_processor/graph/badge.svg)](https://codecov.io/gh/ByronWilliamsCPA/rag_processor)
[![Quality Gate Status](https://sonarcloud.io/api/project_badges/measure?project=ByronWilliamsCPA_rag_processor&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=ByronWilliamsCPA_rag_processor)
[![Security Rating](https://sonarcloud.io/api/project_badges/measure?project=ByronWilliamsCPA_rag_processor&metric=security_rating)](https://sonarcloud.io/summary/new_code?id=ByronWilliamsCPA_rag_processor)
[![Maintainability Rating](https://sonarcloud.io/api/project_badges/measure?project=ByronWilliamsCPA_rag_processor&metric=sqale_rating)](https://sonarcloud.io/summary/new_code?id=ByronWilliamsCPA_rag_processor)
[![REUSE Compliance](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/reuse.yml/badge.svg)](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/reuse.yml)

## CI/CD Status

[![CI Pipeline](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/ci.yml?query=branch%3Amain)
[![Security Analysis](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/security-analysis.yml/badge.svg?branch=main)](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/security-analysis.yml?query=branch%3Amain)
[![Documentation](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/docs.yml/badge.svg?branch=main)](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/docs.yml?query=branch%3Amain)
[![SBOM & Security Scan](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/sbom.yml/badge.svg?branch=main)](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/sbom.yml?query=branch%3Amain)
[![PR Validation](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/pr-validation.yml/badge.svg)](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/pr-validation.yml)
[![Release](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/release.yml/badge.svg)](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/release.yml)
[![PyPI Publish](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/publish-pypi.yml/badge.svg)](https://github.com/ByronWilliamsCPA/rag_processor/actions/workflows/publish-pypi.yml)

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
classifies them, decides which pipeline each belongs to, and tracks job status. The step that hands files to the
downstream services is not built yet; see the [Level 1 architecture](docs/architecture/diagrams/level-1/index.md).

This project provides:

- Authenticated multi-file upload, file-type detection, and routing (FastAPI, Cloudflare Access)
- Redis and RQ job queue with batch status over REST and WebSocket
- Production-ready code with comprehensive testing
- Well-documented API and architecture
- Security-first development practices

## Where this fits in the Foundry pipeline

**Ingest** is the pipeline's front door and its only user-facing service. It accepts uploads, checks file types, records a pipeline selection, and reports job status. Scanned PDFs and images select OCR, born-digital PDFs and documents select DOC_PROCESSING, audio and video select TRANSCRIPTION, and unknown classifications select NONE.

In the target pipeline, Ingest hands off to Prepare-Doc or Prepare-Audio, then Unify, then Chunk, and the pipeline ends at chunks. The current worker stops after pipeline selection because pipeline execution is a no-op placeholder; this service does not yet invoke Prepare-Doc, Prepare-Audio, Unify, or Chunk. Embedding,
vector storage, and search belong to the application that consumes the chunks, not to the pipeline. See
[Pipeline Level 0 architecture](docs/architecture/pipeline-level-0.md) for the full picture.

## Features

- Multi-file ingest endpoint (`POST /api/v1/ingest`) with MIME and magic-byte file type checks and size limits
- Scanned vs born-digital PDF classification and a routing decision per file
- Batch and job status over REST (`GET /api/v1/batch/{batch_id}`, `GET /api/v1/batch/job/{job_id}`)
- WebSocket progress events (`/ws/batch/{batch_id}`)
- Redis and RQ job queue, off by default (`enqueue_enabled`)
- Cloudflare Access JWT authentication
- React upload and status UI

The processing step that calls Prepare-Doc and Prepare-Audio is a placeholder; see
[Level 1 architecture](docs/architecture/diagrams/level-1/index.md).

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

The full stack runs with Docker Compose, including the FastAPI gateway, React frontend, PostgreSQL, Redis, and RQ worker.

### Docker Prerequisites

- Docker and Docker Compose
- Node.js 22.18+ and pnpm (for frontend development without Docker)

### Quick Start (Docker)

```bash
# 1. Clone and enter the project
git clone https://github.com/ByronWilliamsCPA/rag-processor.git
cd rag-processor

# 2. Copy environment template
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

# Check Redis
docker exec rag_processor-redis redis-cli -a redispassword ping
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
uv run uvicorn rag_processor.main:app --reload --host 0.0.0.0 --port 8000
```

**Frontend Development (with hot reload):**

```bash
# Option 1: Run in Docker
docker compose up frontend

# Option 2: Run locally (faster iteration)
cd frontend
pnpm install
pnpm run dev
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
| Database connection error | Wait for PostgreSQL to initialize (check logs) |

## Frontend Development

The frontend is a React + TypeScript application built with Vite.

### Quick Start

```bash
cd frontend
pnpm install
pnpm run dev
```

Frontend runs at <http://localhost:3000> with hot reload.

### Available Scripts

| Command | Description |
|---------|-------------|
| `pnpm run dev` | Start dev server with HMR |
| `pnpm run build` | Build for production |
| `pnpm run test` | Run tests in watch mode |
| `pnpm run lint` | Lint code |
| `pnpm run typecheck` | Run TypeScript type checking |
| `pnpm run generate-client` | Generate API client from OpenAPI |

### API Client Generation

Generate a type-safe TypeScript client from the FastAPI OpenAPI schema:

```bash
# Start backend first
uv run uvicorn rag_processor.main:app &

# Generate client
cd frontend && pnpm run generate-client
```

This creates typed API functions in `frontend/src/client/`.

### Docker

```bash
# Development (with hot reload)
docker compose up frontend

# Production build
docker compose -f docker-compose.yml -f docker-compose.prod.yml up frontend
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

Secrets are managed via [Infisical](https://infisical.com/) instead of environment variables or GitHub Secrets.

**Local Development:**

```bash
# Login to Infisical
infisical login

# Initialize project connection
infisical init

# Run commands with secrets injected
infisical run --env=dev -- uv run python main.py

# Or export secrets to local file
infisical export --env=dev > .env.local
```

**CI/CD Integration:**

- GitHub Actions use Infisical's Machine Identity authentication
- Secrets are injected at runtime, never stored in repositories
- Environment mapping: `main` → `prod`, `develop` → `staging`, `*` → `dev`

### SBOM & Attestation

Software Bill of Materials (SBOM) is generated on every release:

```bash
# Generate SBOM locally
uv run cyclonedx-py environment -o sbom.json

# Verify package attestation
pip-audit --require-hashes
```

**Automated via CI:**

- CycloneDX SBOM generated in JSON and XML formats
- Attestation attached to GitHub releases
- Vulnerability scanning with OSV database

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

3. **Configure CI/CD secrets in Infisical:**

   - `GCP_SA_KEY_BASE64`: Base64-encoded GCP service account key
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

# Run tests
uv run pytest -v

# Run with coverage
uv run pytest --cov=rag_processor --cov-report=html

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

### Claude Code Standards

This project includes standardized Claude Code configuration via git subtree:

**Directory Structure**:

```text
.claude/
├── claude.md          # Project-specific Claude guidelines
└── standard/          # Standard Claude configuration (git subtree)
    ├── CLAUDE.md      # Universal development standards
    ├── commands/      # Custom slash commands
    ├── skills/        # Reusable skills
    └── agents/        # Specialized agents
```

**Updating Standards**:

```bash
# Pull latest standards from upstream
./scripts/update-claude-standards.sh

# Or manually
git subtree pull --prefix .claude/standard \
    https://github.com/williaby/.claude.git main --squash
```

**What's Included**:

- Universal development best practices
- Response-Aware Development (RAD) system for assumption tagging
- Agent assignment patterns and workflow
- Security requirements and pre-commit standards
- Git workflow and commit conventions

**Project-Specific Overrides**: Edit `.claude/claude.md` for project-specific guidelines. See [`.claude/README.md`](.claude/README.md) for details.

### Running Tests

```bash
# Run all tests
uv run pytest -v

# Run specific test file
uv run pytest tests/unit/test_module.py -v

# Run with coverage report
uv run pytest --cov=rag_processor --cov-report=term-missing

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
qlty check --plugin ruff --plugin pyright

# Auto-format code
qlty fmt

# View current configuration
qlty config show
```

**Qlty runs all these tools in a single pass:**

**Python Quality:**

- Ruff (linting + formatting)
- BasedPyright (type checking)
- Bandit (security scanning)

**Security & Secrets:**

- Gitleaks (secrets detection)
- TruffleHog (entropy-based secrets detection)
- OSV Scanner (dependency vulnerabilities)
- Semgrep (advanced SAST)

**File & Configuration:**

- Markdownlint (markdown linting)
- Yamllint (YAML linting)
- Prettier (JSON, YAML, Markdown formatting)
- Actionlint (GitHub Actions workflows)
- Shellcheck (shell script linting)

**Container & Infrastructure** (if Docker enabled):

- Hadolint (Dockerfile linting)
- Trivy (container security scanning)
- Checkov (infrastructure as code security)

**Code Quality Metrics:**

- Complexity analysis (cyclomatic, cognitive)
- Code smells detection
- Maintainability scoring

### Individual Tool Commands (if needed)

```bash
# Format code
uv run ruff format src tests

# Lint and auto-fix
uv run ruff check --fix src tests

# Type checking
uv run basedpyright src

# Security scanning
uv run bandit -r src

# Dependency vulnerabilities
qlty check --plugin osv_scanner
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
- **Coverage**: Maintain 80%+ coverage
- **Markers**: Use pytest markers (`@pytest.mark.unit`, `@pytest.mark.integration`)

### Test Guidelines

```bash
# Run all tests
uv run pytest -v

# Run only unit tests
uv run pytest -v -m unit

# Run only integration tests
uv run pytest -v -m integration

# Run with coverage requirements
uv run pytest --cov=rag_processor --cov-fail-under=80
```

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

Current version: **0.1.0**

### Automated Releases with Semantic Release

This project uses [python-semantic-release](https://python-semantic-release.readthedocs.io/) for automated versioning based on [Conventional Commits](https://www.conventionalcommits.org/).

**How it works:**

1. **Commit messages determine version bumps:**
   - `fix:` commits trigger a **PATCH** release (1.0.0 → 1.0.1)
   - `feat:` commits trigger a **MINOR** release (1.0.0 → 1.1.0)
   - `BREAKING CHANGE:` in commit body or `!` after type triggers **MAJOR** release (1.0.0 → 2.0.0)

2. **On merge to main:**
   - Analyzes commits since last release
   - Determines appropriate version bump
   - Updates version in `pyproject.toml`
   - Generates/updates `CHANGELOG.md`
   - Creates Git tag and GitHub Release
   - Publishes to PyPI (if configured)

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
| `include_caching: no` | `src/*/core/cache.py` |
| `include_docker: no` | `Dockerfile`, `docker-compose*.yml` |
| `use_mkdocs: no` | `mkdocs.yml`, `docs/` |

The CI pipeline includes automated checks for orphaned files to prevent this issue.

## License

MIT License - see [LICENSE](LICENSE) for details.

## Support

- **Issues**: [GitHub Issues](https://github.com/ByronWilliamsCPA/rag-processor/issues)
- **Discussions**: [GitHub Discussions](https://github.com/ByronWilliamsCPA/rag-processor/discussions)
- **Email**: <byron@williamscpa.dev>

## Acknowledgments

Thank you to all contributors and the open-source community!

---

**Made with by [Byron Williams](https://github.com/ByronWilliamsCPA)**
