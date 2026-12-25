---
title: "Known Vulnerabilities"
schema_type: common
status: published
owner: core-maintainer
purpose: "Documented CVEs that cannot be immediately resolved, per project vulnerability policy."
tags:
  - security
  - dependencies
---

Vulnerabilities that cannot be immediately resolved are documented here per project policy.
Each entry must be reassessed quarterly; no entry ages past 60 days without reassessment.
The OpenSSF release gate blocks releases for any vulnerability older than 60 days regardless
of reassessment status.

The corresponding `[tool.pip-audit]` ignore entries in `pyproject.toml` suppress CI failures
for the listed advisory IDs. Entries must be removed from both files once a fix is available.

---

## Active Entries

### CVE-2026-137940

| Field | Value |
| --- | --- |
| **Advisory ID** | CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9) |
| **Package** | `pillow` 13.0.0 |
| **Affected versions** | All releases up to and including 13.0.0 |
| **Severity** | Moderate (local, availability only) |
| **First documented** | 2026-12-25 |
| **Reassess by** | 2027-02-23 |
| **Status** | Fix merged upstream; no fixed release published |

**Vulnerability summary**: Pillow's `ImageMath` integer divide and modulo operators guard
against a zero divisor but not against `INT32_MIN` divided by `-1`. That operation raises a
hardware divide exception and crashes the process.

**Why it cannot be fixed**: 13.0.0 is the latest release and is affected. The upstream fix
([Pillow PR 10641](https://github.com/python-pillow/Pillow/pull/10641)) is merged but not released.

**Exposure assessment**: `pillow` is a runtime dependency through `pdfplumber`, which
`routing/classifier.py` uses to extract text from uploaded PDFs. Neither `rag_processor` nor
`pdfplumber` imports `PIL.ImageMath` (checked by searching the installed environment on
2026-12-25), and an uploaded file cannot cause it to be called. The vulnerable path is unreachable.

**Reassessment checklist**:

- [ ] Check PyPI for a Pillow release newer than 13.0.0 and upgrade
- [ ] Confirm nothing in `src/` or its runtime dependencies imports `PIL.ImageMath`
- [ ] Remove this entry, the `pyproject.toml` ignore entry and the `osv-scanner.toml` entry together

---

### CVE-2026-126190, CVE-2026-126191, CVE-2026-126193

| Field | Value |
| --- | --- |
| **Advisory ID** | CVE-2026-126190, CVE-2026-126191, CVE-2026-126193 |
| **Package** | `soupsieve` 2.10 (locked for Python below 3.11.5 only) |
| **Affected versions** | Below 4.0.0 |
| **First documented** | 2026-12-25 |
| **Reassess by** | 2027-02-23 |
| **Status** | Fixed for Python 3.11.5 and newer (`soupsieve` 4.1.6); no fix for 3.11.0 to 3.11.4 |

**Why it cannot be fixed**: `soupsieve` 4 requires Python 3.11.5 or newer, and this project declares
`requires-python = ">=3.11"`. `uv.lock` therefore carries 2.10 for 3.11.0 to 3.11.4 and 4.1.6 for
everything else. Raising the floor to 3.11.5 would remove the old version.

**Exposure assessment**: `soupsieve` is a development-only dependency (`jupyter` -> `nbconvert` ->
`beautifulsoup4`) and is not in the production image. CI and the image run Python 3.12, which gets the
fixed version. No scanner ignore entry is needed or present.

---

## Secrets Inventory

Repository secrets that are not dependency CVEs but represent configuration-gap risks
are documented here per OSSF-012. Each entry must be reviewed quarterly to confirm the
secret type, scope, and necessity remain appropriate.

### DHI_PAT

| Field | Value |
| --- | --- |
| **Secret name** | `DHI_PAT` |
| **Purpose** | Docker Hub registry authentication for `container-security.yml` (Trivy pull) |
| **Used in workflow** | `.github/workflows/container-security.yml` -- passed as `secrets.DHI_PAT` to `ByronWilliamsCPA/.github/.github/workflows/python-container-security.yml` |
| **Type** | Docker Hub access token (verify: must NOT be a GitHub PAT; rotate if a broad-scope token was set) |
| **Scope** | Read access to Docker Hub registry; should be scoped to `pull` only on the relevant image namespace |
| **Created** | 2026-05-23 (first documented; actual creation date unknown -- verify in Docker Hub account security page) |
| **Quarterly review** | 2026-08-23 |
| **Status** | Pending verification -- confirm token type and scope before next release |

**Action items:**

- [ ] Log in to hub.docker.com, navigate to Account Settings > Security > Access Tokens,
      confirm `DHI_PAT` is a Docker Hub access token (not a GitHub Personal Access Token)
- [ ] Verify the token scope is `Read-only` or `Read, Write` (no Delete or Admin access needed)
- [ ] If the current token is broad-scope or a legacy PAT, rotate it to a scoped Docker Hub
      access token and update the secret in the repository settings
- [ ] Re-document the rotation date in this entry after confirming

---

## Resolved Entries

| Advisory ID | Package | Fixed in | Resolution date |
| --- | --- | --- | --- |
| CVE-2026-1703 | `pip` 25.3 | `pip` 26.1.1 | 2026-05-11 |
| CVE-2026-3219 | `pip` 25.3 | `pip` 26.1.1 | 2026-05-11 |
| CVE-2026-6357 | `pip` 25.3 | `pip` 26.1.1 | 2026-05-11 |
| PYSEC-2022-42969 | `py` 1.11.0 | Advisory no longer reported by OSV or pip-audit | 2026-12-25 |
| PYSEC-2025-183 | `pyjwt` 2.12.1 | Advisory no longer reported for `pyjwt` 2.15.1 | 2026-12-25 |
| PYSEC-2026-89 | `markdown` 3.10 | Advisory no longer reported for `markdown` 3.10.3 | 2026-12-25 |
| PYSEC-2026-161 | `starlette` 0.50.0 | `starlette` 1.6.0 (with FastAPI 0.141.1) | 2026-12-25 |
| PYSEC-2024-277 | `joblib` 1.5.2 | Package no longer in `uv.lock` | 2026-12-25 |
| PYSEC-2026-97 | `nltk` 3.9.4 | Package no longer in `uv.lock` | 2026-12-25 |
| CVE-2026-144333 and 29 related | `filelock` 4.2.5 | `filelock` 4.7.0 | 2026-12-25 |
| CVE-2026-126192 | `soupsieve` 2.9.2 | `soupsieve` 2.10 / 4.1.6 | 2026-12-25 |
| CVE-2026-126347 | `tornado` 6.6 | `tornado` 6.6.2 | 2026-12-25 |
