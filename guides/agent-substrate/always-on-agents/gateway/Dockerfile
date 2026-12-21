FROM python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90 AS downloader

ARG TARGETARCH=amd64
ARG KUBECTL_VERSION=v1.32.2
ARG KUBECTL_SHA256_AMD64=4f6a959dcc5b702135f8354cc7109b542a2933c46b808b248a214c1f69f817ea
ARG KUBECTL_SHA256_ARM64=7381bea99c83c264100f324c2ca6e7e13738a73b8928477ac805991440a065cd
ARG SUBSTRATE_VERSION=v1.0.0
ARG KUBECTL_ATE_SHA256_AMD64=9f2444d8c9327cf3efa13d46468f6d83b856c5080017a29747249e1220605569
ARG KUBECTL_ATE_SHA256_ARM64=7a475bc2592e7ad8eed15c8a27fb5c8986d6ed634b8415e07df7406259b76737

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# Install kubectl and kubectl-ate, verifying against hardcoded SHA-256 ARGs.
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) KUBECTL_SHA="${KUBECTL_SHA256_AMD64}"; ATE_SHA="${KUBECTL_ATE_SHA256_AMD64}" ;; \
      arm64) KUBECTL_SHA="${KUBECTL_SHA256_ARM64}"; ATE_SHA="${KUBECTL_ATE_SHA256_ARM64}" ;; \
      *) echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /usr/local/bin/kubectl \
      "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl"; \
    echo "${KUBECTL_SHA}  /usr/local/bin/kubectl" | sha256sum -c -; \
    chmod 0755 /usr/local/bin/kubectl; \
    curl -fsSL -o /usr/local/bin/kubectl-ate \
      "https://github.com/agent-substrate/substrate/releases/download/${SUBSTRATE_VERSION}/kubectl-ate-linux-${TARGETARCH}"; \
    echo "${ATE_SHA}  /usr/local/bin/kubectl-ate" | sha256sum -c -; \
    chmod 0755 /usr/local/bin/kubectl-ate

FROM python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90 AS runtime

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=downloader /usr/local/bin/kubectl /usr/local/bin/kubectl
COPY --from=downloader /usr/local/bin/kubectl-ate /usr/local/bin/kubectl-ate

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY server.py /app/server.py
COPY session_gateway /app/session_gateway
COPY static /app/static

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin gateway \
    && mkdir -p /var/lib/session-gateway \
    && chown 10001:10001 /var/lib/session-gateway

ENV PORT=8080 \
    DB_PATH=/var/lib/session-gateway/sessions.db \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER 10001
EXPOSE 8080

ENTRYPOINT ["python3", "/app/server.py"]
