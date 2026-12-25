# RAG Processor Frontend

React + TypeScript frontend for RAG Processor.

## Tech Stack

- **React 19** - UI framework
- **TypeScript** - Type safety
- **Vite** - Build tool and dev server
- **Vitest** - Testing framework
- **Axios** - HTTP client
- **ESLint + Prettier** - Code quality

## Quick Start

```bash
# Install dependencies (package-lock.json is an npm lock file)
npm ci

# Start development server (http://localhost:3000)
npm run dev

# Run tests
npm run test

# Build for production
npm run build
```

## Development

### Prerequisites

- Node.js 22.18+ (required by `@hey-api/openapi-ts`)
- Backend API running on port 8000

### Available Scripts

| Command | Description |
|---------|-------------|
| `npm run dev` | Start dev server with HMR |
| `npm run build` | Build for production |
| `npm run preview` | Preview production build |
| `npm run test` | Run tests in watch mode |
| `npm run test:run` | Run tests once |
| `npm run test:coverage` | Run tests with coverage |
| `npm run lint` | Lint code |
| `npm run lint:fix` | Fix lint issues |
| `npm run format` | Format code with Prettier |
| `npm run format:check` | Check formatting (skips the files in `.prettierignore`) |
| `npm run typecheck` | Run TypeScript type checking |
| `npm run test:e2e` | Run the Playwright tests against the dev server |
| `npm run generate-client` | Generate API client from OpenAPI |

### API Integration

The browser talks to one origin only. That server passes `/api/`, `/health/` and `/ws/` on to the backend:

- in development, the Vite dev server, to `API_PROXY_TARGET` (default `http://localhost:8000`)
- in production, nginx (`nginx.conf`), to `http://app:8000`, the backend service in the compose files

`src/lib/api.ts` builds every request and WebSocket URL. Use its `apiUrl()` and `wsUrl()` instead of reading
`VITE_API_URL` elsewhere.

#### Generate TypeScript API Client

Generate a type-safe API client from the FastAPI OpenAPI schema:

```bash
# Make sure backend is running first
cd .. && uv run uvicorn rag_processor.main:app &

# Generate client
npm run generate-client
```

This creates typed API functions in `src/client/`.

### Project Structure

```text
frontend/
├── public/              # Static assets
├── src/
│   ├── assets/          # Images, fonts, etc.
│   ├── client/          # Auto-generated API client
│   ├── components/      # React components
│   ├── hooks/           # Custom React hooks
│   ├── lib/             # API URLs, user parsing, page navigation
│   ├── test/            # Test setup and utilities
│   ├── App.tsx          # Root component
│   ├── App.css          # Root styles
│   ├── main.tsx         # Entry point
│   └── index.css        # Global styles
├── e2e/                 # Playwright tests
├── scripts/             # Smoke test of the production image
├── Dockerfile           # Development and production Docker images
├── nginx.conf           # Production nginx config
└── vite.config.ts       # Vite configuration
```

## Docker

### Development

```bash
# From project root
docker compose up frontend
```

### Production

```bash
# From project root: the frontend is the only published service
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d

# Build the image alone and check it (needs Docker and Python 3)
cd frontend
docker build --target production -t rag_processor-frontend .
scripts/smoke-test-image.sh rag_processor-frontend
```

The image must share a user-defined Docker network with a backend that answers to the name `app` on port 8000. It
starts without the backend and answers API requests with a JSON 502 until the backend is there. `/nginx-health`
reports on nginx itself; `/health/` is the backend's.

With the Cloudflare tunnel (`--profile production`), set the tunnel's public hostname to `http://frontend:80`.
Pointing it at `app:8000` bypasses nginx, so the UI is not served.

nginx adds a content security policy that allows only this origin. A script, font or API from another origin needs a
change in `nginx.conf`.

## Environment Variables

| Variable | Used by | Description | Default |
|----------|---------|-------------|---------|
| `API_PROXY_TARGET` | Dev server | Backend that the dev server forwards to | `http://localhost:8000` |
| `VITE_API_URL` | Build | Origin of the API, without a path, when it is not the UI's own origin. Not for the Docker image | empty: same origin |
| `VITE_CLOUDFLARE_LOGOUT_URL` | Build, Docker build argument | Where Logout leads | `/cdn-cgi/access/logout` |

Create `.env.local` for local overrides (gitignored).

## Testing

```bash
# Run tests in watch mode
npm run test

# Run tests once with coverage
npm run test:coverage
```

Tests use Vitest with React Testing Library.

## Dependency overrides

`package.json` overrides `cross-spawn`, `js-yaml` and `semver` below `@hey-api/openapi-ts`, which pins versions with
known vulnerabilities. Remove the overrides once a release of that package pins fixed versions.
