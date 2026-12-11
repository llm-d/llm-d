FROM python:3.13-slim

ARG TARGETARCH=amd64
ARG KUBECTL_VERSION=v1.32.2
ARG SUBSTRATE_VERSION=v1.0.0

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# Install kubectl and verify its SHA-256 checksum.
RUN set -eux; \
    curl -fsSL -o /usr/local/bin/kubectl \
      "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl"; \
    curl -fsSL -o /tmp/kubectl.sha256 \
      "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl.sha256"; \
    echo "$(cat /tmp/kubectl.sha256)  /usr/local/bin/kubectl" | sha256sum -c -; \
    chmod 0755 /usr/local/bin/kubectl; \
    rm -f /tmp/kubectl.sha256

# Install kubectl-ate plugin from agent-substrate/substrate release and verify SHA-256.
RUN set -eux; \
    ASSET="kubectl-ate-linux-${TARGETARCH}"; \
    BASE_URL="https://github.com/agent-substrate/substrate/releases/download/${SUBSTRATE_VERSION}"; \
    curl -fsSL -o /usr/local/bin/kubectl-ate "${BASE_URL}/${ASSET}"; \
    curl -fsSL -o /tmp/kubectl-ate.sha256 "${BASE_URL}/${ASSET}.sha256"; \
    EXPECTED="$(awk '{print $1}' /tmp/kubectl-ate.sha256)"; \
    echo "${EXPECTED}  /usr/local/bin/kubectl-ate" | sha256sum -c -; \
    chmod 0755 /usr/local/bin/kubectl-ate; \
    rm -f /tmp/kubectl-ate.sha256

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY server.py test_server.py /app/
COPY static /app/static

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin gateway \
    && mkdir -p /var/lib/session-gateway \
    && chown -R 10001:10001 /app /var/lib/session-gateway

ENV PORT=8080 \
    DB_PATH=/var/lib/session-gateway/sessions.db \
    PYTHONUNBUFFERED=1

USER 10001
EXPOSE 8080

ENTRYPOINT ["python3", "/app/server.py"]
