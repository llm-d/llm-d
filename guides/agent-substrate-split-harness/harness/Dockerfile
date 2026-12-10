# Harness image: Codex (agent loop, conversation state, model calls) plus the
# actor-proxy sidecar binary. It runs as an ordinary pod, outside the sandbox.
FROM golang:1.24 AS proxy
WORKDIR /src
COPY actor-proxy/ .
RUN CGO_ENABLED=0 go build -trimpath -o /out/actor-proxy .

FROM debian:bookworm-slim
ARG CODEX_VERSION=0.175.0
ARG TARGETARCH=amd64
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*
RUN set -eux; \
    case "${TARGETARCH}" in amd64) arch=x86_64 ;; arm64) arch=aarch64 ;; *) exit 1 ;; esac; \
    curl -fsSL "https://github.com/openai/codex/releases/download/rust-v${CODEX_VERSION}/codex-${arch}-unknown-linux-musl.tar.gz" \
      | tar -xz -C /usr/local/bin; \
    mv "/usr/local/bin/codex-${arch}-unknown-linux-musl" /usr/local/bin/codex; \
    codex --version
COPY --from=proxy /out/actor-proxy /usr/local/bin/actor-proxy
COPY run-task.sh /usr/local/bin/run-task
ENV CODEX_HOME=/codex-home
ENTRYPOINT ["/usr/local/bin/run-task"]
