# Multi-stage Dockerfile for RAG Processor Frontend
# Based on FastAPI full-stack template best practices

# =============================================================================
# Stage 1: Dependencies
# =============================================================================
FROM node:22-alpine@sha256:968df39aedcea65eeb078fb336ed7191baf48f972b4479711397108be0966920 AS deps

WORKDIR /app

# Copy package files
COPY package*.json ./

# Install dependencies (the build needs the dev dependencies too)
RUN npm ci

# =============================================================================
# Stage 2: Builder
# =============================================================================
FROM node:22-alpine@sha256:968df39aedcea65eeb078fb336ed7191baf48f972b4479711397108be0966920 AS builder

WORKDIR /app

# Copy dependencies from deps stage
COPY --from=deps /app/node_modules ./node_modules

# Copy source code
COPY . .

# There is no argument for the API address: nginx.conf serves the UI and the API
# from one origin, and its content security policy allows no other.
# Only needed when signing out must not use Cloudflare's /cdn-cgi/access/logout.
ARG VITE_CLOUDFLARE_LOGOUT_URL=
ENV VITE_CLOUDFLARE_LOGOUT_URL=${VITE_CLOUDFLARE_LOGOUT_URL}

# Build the application
RUN npm run build

# =============================================================================
# Stage 3: Production (nginx)
# =============================================================================
FROM nginx:alpine@sha256:8b1e78743a03dbb2c95171cc58639fef29abc8816598e27fb910ed2e621e589a AS production

# Metadata labels
LABEL org.opencontainers.image.title="RAG Processor Frontend"
LABEL org.opencontainers.image.description="React-based frontend for RAG pipeline with FastAPI backend integration"
LABEL org.opencontainers.image.authors="Byron Williams <byron@williamscpa.dev>"

# Copy built assets from builder stage
COPY --from=builder /app/dist /usr/share/nginx/html

# Copy nginx configuration
COPY nginx.conf /etc/nginx/conf.d/default.conf

# Create non-root user for nginx
RUN addgroup -g 1001 -S appgroup && \
    adduser -u 1001 -S appuser -G appgroup && \
    chown -R appuser:appgroup /var/cache/nginx && \
    chown -R appuser:appgroup /var/log/nginx && \
    chown -R appuser:appgroup /etc/nginx/conf.d && \
    touch /var/run/nginx.pid && \
    chown -R appuser:appgroup /var/run/nginx.pid

# Expose port 80
EXPOSE 80

# Health check of nginx itself. /health/ belongs to the backend.
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD wget -q --spider http://127.0.0.1/nginx-health || exit 1

# Run as non-root user
USER appuser

CMD ["nginx", "-g", "daemon off;"]

# =============================================================================
# Stage 4: Development (optional - for docker-compose dev)
# =============================================================================
FROM node:22-alpine@sha256:968df39aedcea65eeb078fb336ed7191baf48f972b4479711397108be0966920 AS development

WORKDIR /app

# Copy package files
COPY package*.json ./

# Install all dependencies (including dev)
RUN npm ci

# Copy source code
COPY . .

# Expose Vite dev server port
EXPOSE 3000

# Start development server
CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0"]
