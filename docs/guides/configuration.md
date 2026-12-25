---
title: "Configuration"
schema_type: common
status: published
owner: core-maintainer
purpose: "Configuration guide for RAG Processor."
tags:
  - guide
  - configuration
---

This guide covers all configuration options for RAG Processor.

## Environment Variables

RAG Processor uses environment variables for configuration. This table lists only logging; the full set of
settings (Redis, queue, upload limits, Cloudflare Access) is defined in `src/rag_processor/core/config.py` and
`.env.example`.

| Variable | Description | Default |
|----------|-------------|---------|
| `LOG_LEVEL` | Logging level (DEBUG, INFO, WARNING, ERROR) | `INFO` |
| `JSON_LOGS` | Enable JSON log format | `false` |

## Deployment, authentication and proxies

These settings are read by the API from the environment.

| Variable | Description | Default |
|----------|-------------|---------|
| `RAG_PROCESSOR_ENVIRONMENT` | `development`, `staging` or `production`. Production refuses to start with authentication off | `development` |
| `RAG_PROCESSOR_DOCS_ENABLED` | Serve `/openapi.json`, `/docs` and `/redoc`, which need no sign-in | `true` |
| `RAG_PROCESSOR_JWKS_STALE_SECONDS` | How long cached Cloudflare signing keys outlive their one-hour lifetime while the certs endpoint cannot be reached | `86400` |
| `RAG_PROCESSOR_CORS_ALLOWED_ORIGINS` | JSON array of further origins that may call the API from a browser | `[]` |
| `RAG_PROCESSOR_RATE_LIMIT_TRUSTED_PROXIES` | JSON array of the networks (CIDR) of the reverse proxies in front of the API | `[]` |
| `RAG_PROCESSOR_RATE_LIMIT_CLIENT_IP_HEADER` | Header in which a trusted proxy passes the client's address | `CF-Connecting-IP` |

The API does not start when authentication is on and `RAG_PROCESSOR_CLOUDFLARE_TEAM_DOMAIN` (a host name, without
`https://`) or `RAG_PROCESSOR_CLOUDFLARE_AUDIENCE_TAG` is missing.

### Reverse proxies

Rate limits apply per client address. Behind a proxy every request comes from the proxy, so list its network in
`RAG_PROCESSOR_RATE_LIMIT_TRUSTED_PROXIES`; the header from anyone else is ignored, because a client can send any value.
`docker-compose.prod.yml` uses `X-Forwarded-For` and trusts `172.16.0.0/12`, where Docker usually creates its networks
(override with `RATE_LIMIT_TRUSTED_PROXIES` and `FORWARDED_ALLOW_IPS`).

POST, PUT, PATCH and DELETE requests from a web page are accepted only if the page's origin has the same host and port as
the `Host` header the API receives, or is listed in `RAG_PROCESSOR_CORS_ALLOWED_ORIGINS`. A proxy must therefore pass on
the browser's `Host` header including the port (nginx: `proxy_set_header Host $http_host`), or the public origin must be
listed. Requests without an `Origin` header, such as from `curl`, are not affected.

## Error reporting

Set `SENTRY_DSN` and install the `monitoring` extra to report unhandled errors and error log entries to Sentry.
`SENTRY_ENVIRONMENT`, `SENTRY_RELEASE`, `SENTRY_TRACES_SAMPLE_RATE` and `SENTRY_PROFILES_SAMPLE_RATE` (both `0.1` by
default) are optional. Request bodies, query strings, cookies and tokens are not sent.

## Configuration File

Create a `.env` file in your project root:

```bash
# Logging
LOG_LEVEL=INFO
JSON_LOGS=false

# Add your configuration here
```

## Pydantic Settings

Configuration is managed via Pydantic Settings for type safety:

```python
from rag_processor.core.config import settings

# Access settings
print(settings.log_level)
```

## Development vs Production

### Development

```bash
LOG_LEVEL=DEBUG
JSON_LOGS=false
```

### Production

```bash
LOG_LEVEL=INFO
JSON_LOGS=true
```
