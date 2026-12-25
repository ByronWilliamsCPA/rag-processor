# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| 0.1.x   | :white_check_mark: |

## Reporting a Vulnerability

Please do **not** open a public GitHub issue for security vulnerabilities.

**Preferred channel -- GitHub Private Vulnerability Reporting (private):**
Use [GitHub's Private Vulnerability Reporting](https://github.com/ByronWilliamsCPA/rag-processor/security/advisories/new)
to submit a report. This channel keeps all details confidential until a fix is released.
Private reporting is preferred over email because it keeps the disclosure timeline
and patch coordination private.

**Secondary channel -- encrypted email:**
If you cannot use GitHub's advisory form, email **<byron@williamscpa.dev>** with:

- Description of the vulnerability
- Steps to reproduce
- Potential impact
- Any suggested mitigation

**Response SLA:**
We commit to acknowledging all vulnerability reports within 14 days of submission
(typically within 72 hours). If the vulnerability is confirmed, a fix will be
prioritized and you will be credited in the release notes unless you prefer otherwise.

## Security Surface

This repository contains a RAG (Retrieval-Augmented Generation) pipeline with a
FastAPI backend and React upload and status UI. Primary security concerns and mitigations:

| Attack vector | Mitigation |
| --- | --- |
| **JWT validation** -- Cloudflare Access tokens verified via JWKS | `pyjwt` with JWKS URI; algorithm allow-list enforced; token claims validated on every request |
| **File upload handling** -- PDF ingestion via `pdfplumber` and `python-magic` | File type read from the content before parsing; limits on file count and size; each PDF is classified in a child process with time and memory limits |
| **SSRF** -- request parameters and outbound HTTP calls | URLs in query parameters that point at private addresses or cloud metadata hosts are rejected; outbound calls go only to the services in `config/pipelines.yaml` and do not follow redirects |
| **Redis/RQ job queue** -- deserialization of job payloads | RQ stores jobs with `pickle`, so write access to Redis means code execution in the worker: Redis needs a password and `docker-compose.prod.yml` does not publish it. The only job argument is a job ID |
| **Supply-chain posture** | GitHub Actions pinned to full commit SHAs; Renovate for automated dependency updates; Sigstore-signed releases; org-level rulesets enforce required status checks and secret scanning |

See the "Security Scanning" section below for what runs, and when.

## Security Scanning

Every pull request to `main`:

- Bandit (Python static analysis), in `.github/workflows/security-analysis.yml`
- pip-audit (dependency vulnerabilities), in `.github/workflows/pr-validation.yml`

When the dependencies change, and once a week:

- A vulnerability scan of the SBOM, in `.github/workflows/sbom.yml`

When the Dockerfile, the Compose files or the dependencies change, and once a week:

- Trivy (container image scanning), in `.github/workflows/container-security.yml`

Secret detection with TruffleHog is a local pre-commit hook; no workflow in this repository runs it. OSV-Scanner is
switched off in `security-analysis.yml`.

CodeQL was removed 2026-09: GitHub now bills Advanced Security / Code
Security, so CodeQL code scanning and SARIF ingestion into the Security tab
no longer function. See `CHANGELOG.md`.
