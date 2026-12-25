# Stage 1: Dependencies and Build
FROM node:24-alpine AS builder

WORKDIR /app

# Copy package files
COPY package*.json ./

# Install all dependencies (including devDependencies needed for build)
ENV NEXT_TELEMETRY_DISABLED=1
RUN npm ci --no-audit --no-fund

# Copy source code
COPY . .

# Public Next.js variables are embedded at build time.
ARG NEXT_PUBLIC_API_URL=
ARG NEXT_PUBLIC_WEBSOCKET_ENDPOINT=
ARG NEXT_PUBLIC_ENABLE_GEMINI_DOCUMENT_SEARCH=false
ENV NEXT_PUBLIC_API_URL=$NEXT_PUBLIC_API_URL
ENV NEXT_PUBLIC_WEBSOCKET_ENDPOINT=$NEXT_PUBLIC_WEBSOCKET_ENDPOINT
ENV NEXT_PUBLIC_ENABLE_GEMINI_DOCUMENT_SEARCH=$NEXT_PUBLIC_ENABLE_GEMINI_DOCUMENT_SEARCH

# Build Next.js application
RUN npm run build

# Remove devDependencies after build to reduce image size
RUN npm prune --omit=dev --no-audit --no-fund

# Stage 2: Production Runtime
FROM node:24-alpine AS runner

WORKDIR /app

# Set production environment
ENV NODE_ENV=production
ENV NEXT_TELEMETRY_DISABLED=1

# Create non-root user
RUN addgroup --system --gid 1001 nodejs && \
    adduser --system --uid 1001 nextjs

# Copy built application from builder
COPY --from=builder --chown=nextjs:nodejs /app/.next ./.next
COPY --from=builder --chown=nextjs:nodejs /app/node_modules ./node_modules
COPY --from=builder --chown=nextjs:nodejs /app/package.json ./package.json
COPY --from=builder --chown=nextjs:nodejs /app/public ./public

# Switch to non-root user
USER nextjs

# Expose port
EXPOSE 3000

# Health check
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD node -e "const req = require('http').get('http://localhost:3000/admin', (r) => process.exit((r.statusCode || 500) < 400 ? 0 : 1)); req.on('error', () => process.exit(1));"

# Start Next.js
CMD ["npm", "run", "start"]
