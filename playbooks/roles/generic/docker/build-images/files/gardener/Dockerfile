FROM node:24-slim

# The MCP servers check GitHub's certificate against the system's store, which the slim image lacks.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ADD https://dl.k8s.io/release/v1.37.3/bin/linux/amd64/kubectl /tmp/kubectl
ADD https://github.com/github/github-mcp-server/releases/download/v2.3.0/github-mcp-server_Linux_x86_64.tar.gz /tmp/github-mcp-server.tar.gz
ADD https://github.com/grafana/mcp-grafana/releases/download/v2.7.0/mcp-grafana_Linux_x86_64.tar.gz /tmp/mcp-grafana.tar.gz
RUN cd /tmp \
    && printf '%s\n' \
        '9a1b55af2795b25dd288dbef62387db9b5530087ab918d28c6ad067f2e3cb07c  kubectl' \
        'c420926e6a59bf29b18eb80c36f0f48fafb733c3c008bb1d487c294f4d3c6fd7  github-mcp-server.tar.gz' \
        '7effe16905cfae78590bea387109fe26cfc0a1d03e79ad2dd260f8b1f0ab9025  mcp-grafana.tar.gz' \
        | sha256sum -c - \
    && install -D -m 755 kubectl /usr/local/lib/kubectl/kubectl \
    && tar -xzf github-mcp-server.tar.gz -C /usr/local/bin github-mcp-server \
    && tar -xzf mcp-grafana.tar.gz -C /usr/local/bin mcp-grafana \
    && rm -f /tmp/kubectl /tmp/*.tar.gz

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund
COPY kubectl.sh /usr/local/bin/kubectl
RUN chmod 755 /usr/local/bin/kubectl
COPY run.mjs edit-cap.mjs ./

ENV PATH=/app/node_modules/.bin:$PATH

USER node
WORKDIR /home/node

CMD ["node", "/app/run.mjs"]
