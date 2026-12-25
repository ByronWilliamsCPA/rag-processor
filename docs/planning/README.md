---
title: "Project Planning Documents"
schema_type: planning
status: published
owner: core-maintainer
purpose: "Index of project planning documentation."
tags:
  - planning
  - documentation
component: Context
source: "Project initialization"
---

This directory contains the essential planning documents for RAG Processor.

## Quick Start

Start with [PROJECT-PLAN.md](./PROJECT-PLAN.md). It says what is built, what is next, and which decisions are open. For
where the code stands against the Foundry pipeline, see the
[Level 1 architecture](../architecture/diagrams/level-1/index.md).

## Documents

| Document | Purpose | Status |
|----------|---------|--------|
| [PROJECT-PLAN.md](./PROJECT-PLAN.md) | Status, backlog, risks and open decisions | Maintained |
| [roadmap.md](./roadmap.md) | Order of work and user stories | Maintained |
| [project-vision.md](./project-vision.md) | What and why | Maintained |
| [tech-spec.md](./tech-spec.md) | How it is built | Maintained |
| [adr/](./adr/README.md) | Architecture decisions | ADR-001 |
| `phase-*.md`, `sprint-1-implementation-plan.md` | First plan, December 2025 | Historical |

## Using Documents During Development

### Starting a Session

```text
Load context from:
- project-vision.md sections 2-3
- adr/adr-001-*.md
- tech-spec.md section [relevant section]

Then implement [feature].
```

### Validating Code

```text
Review this code against:
- tech-spec.md section 5 (security)
- adr/adr-001-*.md (relevant decision)

Flag any violations.
```

### Updating Documents

Update documents when:

- **Project plan**: In the pull request that changes what is true
- **ADR**: When making architectural decisions
- **Tech Spec**: When architecture changes
- **PVS**: When scope changes

## Document Relationships

```text
┌─────────────────────────────┐
│   Project Vision & Scope    │  ← WHAT & WHY
└──────────────┬──────────────┘
               │
               ▼
┌─────────────────────────────┐
│  Architecture Decisions     │  ← KEY CHOICES
└──────────────┬──────────────┘
               │
               ▼
┌─────────────────────────────┐
│  Technical Specification    │  ← HOW
└──────────────┬──────────────┘
               │
               ▼
┌─────────────────────────────┐
│  Development Roadmap        │  ← WHEN
└─────────────────────────────┘
```

## More Information

- Skill instructions: `.claude/skills/project-planning/SKILL.md`
- Document templates: `.claude/skills/project-planning/templates/`
- Detailed guidance: `.claude/skills/project-planning/reference/`
