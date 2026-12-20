# syntax=docker/dockerfile:1

# The FROM line names the base image by digest (ADR-021). Tag at pin time:
# node:20-slim. To bump, replace the digest on every FROM line.

# Dev image: all dependencies from package-lock.json, Vite dev server with
# hot reload on port 3000. It is the only stage, so a plain `docker build` targets it too.
FROM node:20-slim@sha256:2cf067cfed83d5ea958367df9f966191a942351a2df77d6f0193e162b5febfc0 AS dev
# node:20 is end-of-life upstream: its image gets no rebuilds. Apply the Debian security updates and
# replace the npm bundled in the image (its tar, pacote and glob carry HIGH CVEs) so `trivy` is green.
# To bump, change the npm version here; it needs Node ^20.17.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && find /var/lib/apt/lists -type f -delete \
    && npm install -g npm@11.21.3
WORKDIR /app
# The base image ships a non-root `node` user (uid 1000).
RUN chown node:node /app
USER node
COPY --chown=node:node package.json package-lock.json ./
RUN npm ci
COPY --chown=node:node . .
EXPOSE 3000
CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0", "--port", "3000"]
