# Fleet driver image: python, kubectl, the kubectl-ate plugin (built from the
# Agent Substrate release installed on the cluster), the driver script, and the
# harness Job template it renders.
FROM golang:1.27 AS ate
ARG SUBSTRATE_VERSION=v1.0.0
RUN git clone --depth 1 --branch ${SUBSTRATE_VERSION} https://github.com/agent-substrate/substrate /src \
 && cd /src && CGO_ENABLED=0 go build -trimpath -o /out/kubectl-ate ./cmd/kubectl-ate

FROM python:3.13-slim
ARG KUBECTL_VERSION=v1.37.0
ARG TARGETARCH=amd64
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
 && curl -fsSLo /usr/local/bin/kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl" \
 && chmod +x /usr/local/bin/kubectl \
 && apt-get purge -y curl && rm -rf /var/lib/apt/lists/*
COPY --from=ate /out/kubectl-ate /usr/local/bin/kubectl-ate
COPY scripts/fleet_driver.py /opt/driver/fleet_driver.py
COPY manifests/harness-job.yaml.tmpl /opt/driver/harness-job.yaml.tmpl
ENV JOB_TEMPLATE=/opt/driver/harness-job.yaml.tmpl
WORKDIR /opt/driver
