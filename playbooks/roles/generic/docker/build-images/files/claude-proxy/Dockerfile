FROM node:24-slim

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund
COPY server.mjs ./

ENV PATH=/app/node_modules/.bin:$PATH
EXPOSE 8080

USER node
WORKDIR /home/node

CMD ["node", "/app/server.mjs"]
