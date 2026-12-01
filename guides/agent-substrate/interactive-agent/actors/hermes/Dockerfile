# Generic developer-ready Hermes Agent sandbox image for interactive sessions
# on GKE Agent Substrate + llm-d.
#
# Build from the parent `guides/agent-substrate/` context so this image reuses
# `hermes/actor/{warmup.py,entrypoint.sh,hermes-persona.md}` without duplication
# while layering the interactive-agent `sitecustomize.py` turn tracer:
#   docker build --platform linux/amd64 \
#     -f guides/agent-substrate/interactive-agent/actors/hermes/Dockerfile \
#     -t <registry>/<repo>/hermes-interactive:5ffbea8 \
#     guides/agent-substrate
#
# Contains standard CLI developer tooling (git, curl, ripgrep, Go) and zero
# pre-cloned repositories or embedded credentials.
FROM python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/data \
    HERMES_HOME=/data/.hermes \
    API_SERVER_HOST=0.0.0.0 \
    API_SERVER_PORT=80 \
    PATH="/usr/local/go/bin:/data/go/bin:${PATH}"

# Pinned by commit so golden gVisor snapshots remain reproducible across builds.
ARG HERMES_REF=5ffbea81e995aaa3b6b6b5ba81d1f453a6b88ef8
ARG GO_VERSION=1.27.4
ARG GO_SHA256=7226736c2339719cda28fbf3a54d71aa63bcefe376e98cef00034268dab24840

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
    && HERMES_NIX_BUILD=1 pip install \
      "hermes-agent[homeassistant] @ git+https://github.com/NousResearch/hermes-agent.git@${HERMES_REF}" \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /workspace /data/.hermes

COPY interactive-agent/actors/hermes/sitecustomize.py /usr/local/lib/python3.13/site-packages/sitecustomize.py
COPY hermes/actor/entrypoint.sh /usr/local/bin/hermes-entrypoint
COPY hermes/actor/warmup.py hermes/actor/hermes-persona.md /opt/hermes/
COPY interactive-agent/actors/hermes/config.yaml.tmpl /opt/hermes/config.yaml.tmpl
RUN chmod +x /usr/local/bin/hermes-entrypoint

WORKDIR /workspace
EXPOSE 80 8081
ENTRYPOINT ["/usr/local/bin/hermes-entrypoint"]
