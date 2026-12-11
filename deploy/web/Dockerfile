# Both single-page apps, built and served by one nginx (M-37). Built from the
# repository root (deploy/compose.yaml); the root .dockerignore allow-lists
# the two frontend folders.
FROM node:20-slim AS agent-ui
WORKDIR /src
COPY campusagent/frontend/package.json campusagent/frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY campusagent/frontend/ .
ARG AGENT_API_URL=http://localhost:8001
ENV VITE_API_BASE_URL=${AGENT_API_URL}
RUN npm run build

FROM node:20-slim AS brain-ui
WORKDIR /src
COPY campusbrain/frontend/package.json campusbrain/frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY campusbrain/frontend/ .
ARG BRAIN_API_URL=http://localhost:8000
ENV VITE_API_BASE_URL=${BRAIN_API_URL}
RUN npm run build

FROM nginx:1.27-alpine
COPY deploy/web/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=agent-ui /src/dist /usr/share/nginx/agent
COPY --from=brain-ui /src/dist /usr/share/nginx/brain
EXPOSE 8080 8081
