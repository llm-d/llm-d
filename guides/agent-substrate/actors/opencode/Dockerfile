# Generic developer-ready OpenCode sandbox image for interactive sessions
# on GKE Agent Substrate + llm-d.
#
# Implements the same 2-port actor contract as `actors/hermes/`
# (port 80 `/v1/chat/completions`, port 8081 `/ready`) by fronting a local
# `opencode serve` daemon (`127.0.0.1:4096`) and routing its outbound OpenAI
# calls through an in-container loopback tracing proxy (`127.0.0.1:8082`) to
# `MODEL_BASE_URL` with `X-Session-Id`, `X-Agent-Turn-Trace`, `agent.turn.trace`,
# and `agent.tool.progress`.
#
# Build directly from this directory:
#   docker build --platform linux/amd64 \
#     -t <registry>/<repo>/opencode-interactive:v1.19.6 \
#     guides/agent-substrate/actors/opencode
#
# Contains standard CLI developer tooling (git, curl, ripgrep, Go) and zero
# pre-cloned repositories or embedded credentials.
FROM python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/data \
    XDG_DATA_HOME=/data/.local/share \
    XDG_CONFIG_HOME=/data/.config \
    XDG_STATE_HOME=/data/.local/state \
    XDG_CACHE_HOME=/data/.cache \
    OPENCODE_CONFIG=/data/.config/opencode/opencode.json \
    OPENCODE_DISABLE_AUTOUPDATE=1 \
    OPENCODE_DISABLE_MODELS_FETCH=1 \
    OPENCODE_DISABLE_LSP_DOWNLOAD=1 \
    OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER=1 \
    OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS=300000 \
    OPENCODE_DISABLE_TERMINAL_TITLE=1 \
    API_SERVER_HOST=0.0.0.0 \
    API_SERVER_PORT=80 \
    PATH="/usr/local/go/bin:/data/go/bin:${PATH}"

ARG GO_VERSION=1.27.4
ARG GO_SHA256=7226736c2339719cda28fbf3a54d71aa63bcefe376e98cef00034268dab24840
ARG OPENCODE_VERSION=1.19.6
ARG OPENCODE_SHA256=8443113b3f3dfebf8b0fa91c4377e5519a62b9231732d9344a5df001e4a852b3

# hadolint ignore=DL3008,DL3013
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      git \
      ripgrep \
    && curl -fsSL "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz" -o /tmp/go.tar.gz \
    && echo "${GO_SHA256}  /tmp/go.tar.gz" | sha256sum -c - \
    && tar -C /usr/local -xzf /tmp/go.tar.gz \
    && rm -f /tmp/go.tar.gz \
    && ln -sf /usr/local/go/bin/go /usr/local/go/bin/gofmt /usr/local/bin/ \
    && sed -i 's/^GOTOOLCHAIN=auto$/GOTOOLCHAIN=local/' /usr/local/go/go.env \
    && printf 'CGO_ENABLED=0\n' >> /usr/local/go/go.env \
    && curl -fsSL "https://github.com/anomalyco/opencode/releases/download/v${OPENCODE_VERSION}/opencode-linux-x64-baseline.tar.gz" -o /tmp/opencode.tar.gz \
    && echo "${OPENCODE_SHA256}  /tmp/opencode.tar.gz" | sha256sum -c - \
    && mkdir -p /tmp/opencode-extract \
    && tar -C /tmp/opencode-extract -xzf /tmp/opencode.tar.gz \
    && install -m 0755 /tmp/opencode-extract/opencode /usr/local/bin/opencode \
    && rm -rf /tmp/opencode.tar.gz /tmp/opencode-extract \
    && /usr/local/bin/opencode --version \
    && pip install "aiohttp>=3.10.0,<4" \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /workspace /data /data/.config/opencode /data/.local/share /data/.local/state /data/.cache /opt/opencode

COPY opencode.json.tmpl adapter.py /opt/opencode/
COPY entrypoint.sh /usr/local/bin/opencode-entrypoint
RUN chmod +x /usr/local/bin/opencode-entrypoint

WORKDIR /workspace
EXPOSE 80 8081
ENTRYPOINT ["/usr/local/bin/opencode-entrypoint"]
