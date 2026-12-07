# syntax=docker/dockerfile:1

# ---- base: install dependencies ----
FROM node:22-alpine AS base
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci

# ---- dev: Vite dev server with hot reload (source is bind-mounted by compose) ----
FROM base AS dev
COPY . .
EXPOSE 5173
CMD ["npm", "run", "dev"]

# ---- build: produce static assets ----
FROM base AS build
COPY . .
RUN npm run build

# ---- prod: serve static build with nginx, proxy /api to the RAG service and /agent to the agent ----
FROM nginx:1.27-alpine AS prod
COPY nginx.conf /etc/nginx/templates/default.conf.template
COPY --from=build /app/dist /usr/share/nginx/html
ENV AGENT_DNS=127.0.0.11 \
    RAG_API_URL=http://rag:8000 \
    AGENT_API_URL=http://agent-api:8001
EXPOSE 80
