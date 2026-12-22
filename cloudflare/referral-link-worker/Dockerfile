# Deploys the referral link Worker to Cloudflare, then exits.
#
#   docker compose run --rm deploy
#
# Needs CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID and REFERRAL_WORKER_SECRET
# (see deploy.env.example). Nothing secret is baked into the image.
FROM node:22-slim

# Pinned so a new Wrangler release cannot change a deploy unnoticed.
ARG WRANGLER_VERSION=4.176.2
RUN npm install --global "wrangler@${WRANGLER_VERSION}" \
    && npm cache clean --force

ENV CI=true \
    WRANGLER_SEND_METRICS=false \
    NODE_ENV=production

USER node
WORKDIR /home/node/worker
COPY --chown=node:node package.json wrangler.toml deploy.sh ./
COPY --chown=node:node src ./src
COPY --chown=node:node test ./test

ENTRYPOINT ["sh", "./deploy.sh"]
