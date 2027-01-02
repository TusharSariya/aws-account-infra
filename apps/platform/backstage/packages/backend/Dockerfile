FROM node:24-trixie-slim@sha256:fc3d17e5f2086c620cceb5410af6a7b1e44e6e3079865fbd991101784c896fe6
WORKDIR /app
RUN chown node:node /app && corepack enable
USER node
ENV NODE_ENV=production
COPY --chown=node:node yarn.lock package.json .yarnrc.yml backstage.json packages/backend/dist/skeleton.tar.gz ./
RUN tar xzf skeleton.tar.gz && rm skeleton.tar.gz && yarn workspaces focus --all --production
COPY --chown=node:node packages/backend/dist/bundle.tar.gz app-config.yaml ./
RUN tar xzf bundle.tar.gz && rm bundle.tar.gz
COPY --chown=node:node catalog /catalog
CMD ["node", "packages/backend", "--config", "app-config.yaml"]
