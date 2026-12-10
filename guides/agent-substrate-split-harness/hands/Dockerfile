# Hands image: the only thing that runs inside the Agent Substrate gVisor
# sandbox. It holds the repositories the agent works on, the toolchain to build
# and test them, and Codex's standalone exec-server, which executes the
# harness's shell and file-system calls. It holds no model credentials and the
# actor's EgressPolicy denies all outbound traffic, so every dependency the tasks
# need is installed here at build time.
FROM python:3.13-slim

ARG CODEX_VERSION=0.175.0
ARG TARGETARCH=amd64

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git ripgrep \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir pytest==8.4.2

# codex-exec-server is a statically linked (musl) binary published with every
# Codex release; it speaks the exec-server JSON-RPC protocol over WebSocket.
RUN set -eux; \
    case "${TARGETARCH}" in amd64) arch=x86_64 ;; arm64) arch=aarch64 ;; *) exit 1 ;; esac; \
    curl -fsSL "https://github.com/openai/codex/releases/download/rust-v${CODEX_VERSION}/codex-exec-server-${arch}-unknown-linux-musl.tar.gz" \
      | tar -xz -C /usr/local/bin; \
    mv "/usr/local/bin/codex-exec-server-${arch}-unknown-linux-musl" /usr/local/bin/codex-exec-server; \
    codex-exec-server --help >/dev/null

# Each task is a small git repository with a failing test suite.
COPY tasks/ /workspace/
RUN set -eux; \
    git config --global user.email agent@example.com; \
    git config --global user.name agent; \
    git config --global --add safe.directory '*'; \
    for d in /workspace/*/; do (cd "$d" && git init -q && git add -A && git commit -qm "initial import"); done

WORKDIR /workspace
EXPOSE 80
# Listen on IPv4: Agent Substrate routes actor ingress over the actor's IPv4
# network and does not support IPv6-only listeners.
ENTRYPOINT ["codex-exec-server", "--listen", "ws://0.0.0.0:80"]
