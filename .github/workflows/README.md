# GitHub Actions Workflows

This project uses **org-level reusable workflows** for consistency and maintainability across all ByronWilliamsCPA projects.

## Architecture

```text
┌─────────────────────────────────────────┐
│  rag_processor        │
│  (This Repository)                      │
│                                         │
│  ┌───────────────────────────────────┐ │
│  │ Caller Workflows (.github/        │ │
│  │ workflows/*.yml)                   │ │
│  │                                    │ │
│  │ • ci.yml                           │ │
│  │ • security-analysis.yml            │ │
│  │ • release.yml                      │ │
│  │ • sbom.yml                         │ │
│  │ • docs.yml                         │ │
│  │ • publish-pypi.yml                 │ │
│  └───────────────────────────────────┘ │
│              │                          │
│              │ uses:                    │
│              ▼                          │
└─────────────────────────────────────────┘
               │
               │
┌──────────────▼──────────────────────────┐
│  ByronWilliamsCPA  │
│  /.github Repository                    │
│  (Organization-Level)                   │
│                                         │
│  ┌───────────────────────────────────┐ │
│  │ Reusable Workflows (.github/      │ │
│  │ workflows/*.yml)                   │ │
│  │                                    │ │
│  │ • python-ci.yml                    │ │
│  │ • python-security-analysis.yml     │ │
│  │ • python-release.yml               │ │
│  │ • python-sbom.yml                  │ │
│  │ • python-docs.yml                  │ │
│  │ • python-publish-pypi.yml          │ │
│  └───────────────────────────────────┘ │
└─────────────────────────────────────────┘
```

## Workflow Descriptions

### CI Pipeline (`ci.yml`)
**Calls**: `ByronWilliamsCPA/.github/.github/workflows/python-ci.yml`, pinned to a commit

Comprehensive CI with:
- Testing on Python 3.12
- UV dependency management
- Ruff linting and formatting
- BasedPyright type checking (strict mode)
- Codecov integration

The caller also has jobs of its own:

- **Full Test Suite**: every test, with the 80% coverage floor. The shared workflow skips its test jobs on some pull
  requests; this job always runs.
- **Playwright E2E Tests** and **Container Smoke Test**
- **CI Gate**: fails unless all of the above succeeded

**Triggers**: Push/PR to main branches, merge queue, manual dispatch

---

### Security Analysis (`security-analysis.yml`)
**Calls**: `ByronWilliamsCPA/.github/.github/workflows/python-security-analysis.yml`, pinned to a commit

Security scanning with:
- Bandit static security analysis

OSV-Scanner is switched off (`run-osv: false`; the reason is in the workflow file). Dependencies are audited with
pip-audit in `pr-validation.yml`.

> **Note (2026-09):** CodeQL advanced analysis and the dependency-review
> action no longer function; GitHub now bills Advanced Security / Code
> Security. `run-dependency-review` is still passed to the shared reusable
> workflow above (left for a coordinated follow-up so its `true` default
> is not silently re-enabled), and `run-codeql` is already `false` here.
> The standalone `codeql.yml` and `dependency-review.yml` workflow files
> have been removed from this repo.

**Triggers**: Push/PR to main, weekly schedule, manual dispatch

---

### Documentation (`docs.yml`)
**Calls**: `ByronWilliamsCPA/.github/.github/workflows/python-docs.yml`, pinned to a commit

Documentation build and deployment:
- MkDocs build with Material theme
- Link validation
- Deployment to GitHub Pages (on push to main)

**Triggers**: Push/PR affecting docs, manual dispatch
---

### PR Validation (`pr-validation.yml`)

Jobs defined in this repository:
- Dead code check with Vulture; any finding fails
- Documentation links: a broken link between files fails; broken external links are only reported
- Lock file check and pip-audit

**Triggers**: PR to main branches, merge queue

---

### Publish to PyPI (`publish-pypi.yml`)
**Calls**: `ByronWilliamsCPA/.github/.github/workflows/python-publish-pypi.yml`, pinned to a commit

Package publishing with:
- OIDC trusted publishing (no API tokens needed)
- Test PyPI validation
- SBOM generation
- Signed releases

**Triggers**: Manual dispatch only, and it does nothing unless the repository variable `PYPI_PUBLISH_ENABLED` is
`true`. Publishing is off: the project is not registered on PyPI. There is no release trigger, because releases are
created with `GITHUB_TOKEN` and GitHub starts no workflow for events made with that token.

---

### Release (`release.yml`)
**Calls**: `ByronWilliamsCPA/.github/.github/workflows/python-release.yml`, pinned to a commit

Reads the commits since the last release and creates the tag and GitHub release. Publishing to PyPI is off
(`publish-to-pypi: false`). The release job signs the files it attaches (`.sigstore.json`); provenance is added by
`slsa-provenance.yml`.

**Triggers**: After CI succeeds on main, manual dispatch

---

### SBOM & Security Scan (`sbom.yml`)
**Calls**: `ByronWilliamsCPA/.github/.github/workflows/python-sbom.yml`, pinned to a commit

Software Bill of Materials and vulnerability scanning:
- CycloneDX SBOM generation
- Vulnerability scanning of the dependencies
- License compliance checking

**Triggers**: Push/PR affecting pyproject.toml or uv.lock, weekly schedule, manual dispatch

---

## Benefits of Org-Level Reusable Workflows

### ✅ **Consistency**
All projects use the same tested CI/CD pipeline configuration.

### ✅ **Maintainability**
- Update workflows once at org level
- A project picks up the change when it moves its pin

### ✅ **Reduced Duplication**
- The shared steps are not copied into each repository

### ✅ **Version Control**
- Each call is pinned to a commit SHA
- Rolling back means moving the pin back

### ✅ **Security**
- Centralized security updates
- Consistent security practices across org

---

## Configuration

Caller workflows are configured via `with:` parameters. See individual workflow files for available options.

Example customization:
```yaml
jobs:
  ci:
    uses: ByronWilliamsCPA/.github/.github/workflows/python-ci.yml@main
    with:
      python-versions: '["3.11", "3.12", "3.13"]'  # Test multiple versions
      coverage-threshold: 85                        # Higher threshold
      basedpyright-strict: true                      # Strict type checking
```

---

## Local Development

Workflows can be tested locally using [act](https://github.com/nektos/act):

```bash
# Test CI workflow
act -j ci

# Test security workflow
act -j security

# Test with specific event
act push -j ci
```

---

## Troubleshooting

### Workflow Fails to Find Reusable Workflow
**Error**: `Workflow file not found`

**Solution**: Ensure the org-level `.github` repository exists and workflows are at:
```text
ByronWilliamsCPA/.github/.github/workflows/*.yml
```

### Permission Denied
**Error**: `Resource not accessible by integration`

**Solution**: Check workflow permissions. Caller workflows inherit permissions from reusable workflows, but may need additional `permissions:` blocks.

### Secrets Not Available
**Error**: `Secret not found`

**Solution**: Add secrets at repository or organization level:
- Repository Settings → Secrets and variables → Actions
- Organization Settings → Secrets and variables → Actions

---

## Documentation

- [GitHub Reusable Workflows Docs](https://docs.github.com/en/actions/using-workflows/reusing-workflows)
- [Org-Level Workflow Source](https://github.com/ByronWilliamsCPA/.github/tree/main/.github/workflows)
- [Project Contributing Guide](../../CONTRIBUTING.md)

---

**Last Updated**: RAG Processor generated from template
**Org Workflows Version**: `@main` (auto-updates with org changes)
