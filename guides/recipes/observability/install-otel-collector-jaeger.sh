#!/usr/bin/env bash
# -*- indent-tabs-mode: nil; tab-width: 4; sh-indentation: 4; -*-

set -euo pipefail

### GLOBALS ###
NAMESPACE=""
ACTION="install"
GKE_CLOUD_TRACE="false"
TEMPO="false"

### HELP & LOGGING ###
print_help() {
  cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Deploy or remove an OpenTelemetry Collector and tracing backend (Jaeger or
Google Cloud Trace on GKE) for llm-d distributed tracing. Components in the
same namespace export traces to http://otel-collector:4317.

If --gke is set, the collector is deployed with the Google Cloud Trace
exporter (no Jaeger Deployment is created). Otherwise, Jaeger is deployed and,
if the OpenTelemetry Operator CRD is detected, the collector is deployed as an
OpenTelemetryCollector CR (or a standalone Deployment when the operator is not
installed).

If --tempo is set, Grafana Tempo is deployed next to Jaeger and the collector
exports every trace to both. Tempo answers TraceQL queries over span
attributes, which per-request and per-session Grafana views need.

Options:
  -n, --namespace NAME   Target namespace (required)
  --gke                  Export traces to Google Cloud Trace instead of Jaeger
  --tempo                Also deploy Grafana Tempo and export traces to it
  -u, --uninstall        Remove OTel Collector, Jaeger and Tempo
  -h, --help             Show this help and exit

Examples:
  $(basename "$0") -n my-namespace          # Install OTel Collector + Jaeger
  $(basename "$0") --tempo -n my-namespace  # Install OTel Collector + Jaeger + Tempo
  $(basename "$0") --gke -n my-namespace    # Install OTel Collector for Google Cloud Trace
  $(basename "$0") -u -n my-namespace       # Uninstall from 'my-namespace'
EOF
}

# ANSI colour helpers
COLOR_RESET=$'\e[0m'
COLOR_GREEN=$'\e[32m'
COLOR_RED=$'\e[31m'
COLOR_BLUE=$'\e[34m'

log_info()    { echo "${COLOR_BLUE}[INFO]  $*${COLOR_RESET}"; }
log_success() { echo "${COLOR_GREEN}[OK]    $*${COLOR_RESET}"; }
log_error()   { echo "${COLOR_RED}[ERROR] $*${COLOR_RESET}" >&2; }
fail()        { echo "${COLOR_RED}[ERROR] $*${COLOR_RESET}" >&2; exit 1; }

### ARG PARSING ###
parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -n|--namespace) NAMESPACE="$2"; shift 2 ;;
      --gke)          GKE_CLOUD_TRACE="true"; shift ;;
      --tempo)        TEMPO="true"; shift ;;
      -u|--uninstall) ACTION="uninstall"; shift ;;
      -h|--help)      print_help; exit 0 ;;
      *)              fail "Unknown option: $1" ;;
    esac
  done
  if [[ "$GKE_CLOUD_TRACE" == "true" && "$TEMPO" == "true" ]]; then
    fail "--tempo and --gke cannot be combined: --gke exports to Google Cloud Trace only."
  fi
}

require_namespace() {
  if [[ -z "$NAMESPACE" ]]; then
    fail "Namespace is required. Use -n <namespace> to specify the target namespace."
  fi
}

### DETECTION ###
otel_operator_available() {
  kubectl get crd opentelemetrycollectors.opentelemetry.io &>/dev/null
}

### ACTIONS ###
# Adds otel-collector-tempo-exporter.yaml to the collector config that was just
# applied. The operator CR holds the config as YAML, so a merge patch adds the
# settings. The standalone ConfigMap holds it as one string, so the settings go
# into a second file there, and the collector merges both --config files.
add_tempo_exporter() {
  local kind="$1"
  local exporter_config="${TRACING_DIR}/otel-collector-tempo-exporter.yaml"
  if [[ ! -f "$exporter_config" ]]; then
    fail "Tempo exporter config not found at: ${exporter_config}"
  fi
  # The settings without comments, indented to sit under a key of the patch.
  local settings
  settings="$(sed -e '/^#/d' -e 's/^/    /' "$exporter_config")"

  log_info "Adding the Tempo exporter to the collector config..."
  if [[ "$kind" == "operator" ]]; then
    kubectl patch opentelemetrycollector otel -n "${NAMESPACE}" --type merge \
      -p "$(printf 'spec:\n  config:\n%s\n' "$settings")"
  else
    kubectl patch configmap otel-collector-config -n "${NAMESPACE}" --type merge \
      -p "$(printf 'data:\n  tempo.yaml: |\n%s\n' "$settings")"
    kubectl patch deployment otel-collector -n "${NAMESPACE}" --type strategic \
      -p '{"spec":{"template":{"spec":{"containers":[{"name":"otel-collector","args":["--config=/etc/otel/config.yaml","--config=/etc/otel/tempo.yaml"]}]}}}}'
  fi
}

install() {
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  TRACING_DIR="${SCRIPT_DIR}/tracing"

  # Create namespace if needed
  if ! kubectl get namespace "${NAMESPACE}" &>/dev/null; then
    log_info "Creating namespace '${NAMESPACE}'..."
    kubectl create namespace "${NAMESPACE}"
  fi

  if [[ "$GKE_CLOUD_TRACE" == "true" ]]; then
    GKE_MANIFEST="${TRACING_DIR}/otel-collector-gke.yaml"
    if [[ ! -f "$GKE_MANIFEST" ]]; then
      fail "GKE OTel Collector manifest not found at: ${GKE_MANIFEST}"
    fi
    log_info "Deploying OTel Collector (Google Cloud Trace exporter) into namespace '${NAMESPACE}'..."
    kubectl apply -n "${NAMESPACE}" -f "${GKE_MANIFEST}"
    log_success "OTel Collector (Google Cloud Trace) deployed successfully."
    echo ""
    log_info "Components should export OTLP traces to:"
    echo "  http://otel-collector.${NAMESPACE}.svc.cluster.local:4317"
    echo "  (or simply http://otel-collector:4317 from the same namespace)"
    echo ""
    log_info "View traces in Google Cloud Trace Explorer:"
    echo "  https://console.cloud.google.com/traces/explorer"
    return
  fi

  log_info "Deploying OTel Collector + Jaeger into namespace '${NAMESPACE}'..."

  JAEGER_MANIFEST="${TRACING_DIR}/jaeger-all-in-one.yaml"
  if [[ ! -f "$JAEGER_MANIFEST" ]]; then
    fail "Jaeger manifest not found at: ${JAEGER_MANIFEST}"
  fi

  # Deploy Jaeger
  log_info "Deploying Jaeger all-in-one..."
  kubectl apply -n "${NAMESPACE}" -f "${JAEGER_MANIFEST}"

  if [[ "$TEMPO" == "true" ]]; then
    TEMPO_MANIFEST="${TRACING_DIR}/tempo.yaml"
    if [[ ! -f "$TEMPO_MANIFEST" ]]; then
      fail "Tempo manifest not found at: ${TEMPO_MANIFEST}"
    fi
    log_info "Deploying Grafana Tempo..."
    kubectl apply -n "${NAMESPACE}" -f "${TEMPO_MANIFEST}"
  fi

  # Deploy OTel Collector (operator CR or standalone)
  STANDALONE_MANIFEST="${TRACING_DIR}/otel-collector.yaml"
  if otel_operator_available; then
    COLLECTOR_MANIFEST="${TRACING_DIR}/otel-collector-operator.yaml"
    if [[ -f "$COLLECTOR_MANIFEST" ]]; then
      log_info "OpenTelemetry Operator detected -- deploying collector as OpenTelemetryCollector CR..."
      kubectl apply -n "${NAMESPACE}" -f "${COLLECTOR_MANIFEST}"
      COLLECTOR_KIND="operator"
    elif [[ -f "$STANDALONE_MANIFEST" ]]; then
      log_info "OpenTelemetry Operator detected but operator manifest not found -- falling back to standalone collector..."
      kubectl apply -n "${NAMESPACE}" -f "${STANDALONE_MANIFEST}"
      COLLECTOR_KIND="standalone"
    else
      fail "No OTel Collector manifest found in: ${TRACING_DIR}"
    fi
  else
    if [[ ! -f "$STANDALONE_MANIFEST" ]]; then
      fail "OTel Collector standalone manifest not found at: ${STANDALONE_MANIFEST}"
    fi
    log_info "OpenTelemetry Operator not found -- deploying standalone collector..."
    kubectl apply -n "${NAMESPACE}" -f "${STANDALONE_MANIFEST}"
    COLLECTOR_KIND="standalone"
  fi

  if [[ "$TEMPO" == "true" ]]; then
    add_tempo_exporter "$COLLECTOR_KIND"
  fi

  if [[ "$TEMPO" == "true" ]]; then
    log_success "OTel Collector, Jaeger and Tempo deployed successfully."
  else
    log_success "OTel Collector + Jaeger deployed successfully."
  fi
  echo ""
  log_info "Access the Jaeger UI with:"
  echo "  kubectl port-forward -n ${NAMESPACE} svc/jaeger-collector 16686:16686"
  echo "  Then open http://localhost:16686"
  echo ""
  if [[ "$TEMPO" == "true" ]]; then
    log_info "Tempo answers queries at:"
    echo "  http://tempo.${NAMESPACE}.svc.cluster.local:3200"
    echo ""
  fi
  log_info "Components should export OTLP traces to:"
  echo "  http://otel-collector.${NAMESPACE}.svc.cluster.local:4317"
  echo "  (or simply http://otel-collector:4317 from the same namespace)"
  echo ""
  log_info "To add the traces to Grafana and link its latency exemplars to them, re-run install-prometheus-grafana.sh."
}

uninstall() {
  log_info "Removing OTel Collector, Jaeger and Tempo from namespace '${NAMESPACE}'..."

  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  TRACING_DIR="${SCRIPT_DIR}/tracing"

  # Remove OTel Collector (try all variants)
  if otel_operator_available; then
    OPERATOR_MANIFEST="${TRACING_DIR}/otel-collector-operator.yaml"
    if [[ -f "$OPERATOR_MANIFEST" ]]; then
      kubectl delete -n "${NAMESPACE}" -f "${OPERATOR_MANIFEST}" --ignore-not-found
    fi
  fi

  for manifest in "${TRACING_DIR}/otel-collector.yaml" "${TRACING_DIR}/otel-collector-gke.yaml"; do
    if [[ -f "$manifest" ]]; then
      kubectl delete -n "${NAMESPACE}" -f "$manifest" --ignore-not-found
    fi
  done

  # Remove Jaeger
  JAEGER_MANIFEST="${TRACING_DIR}/jaeger-all-in-one.yaml"
  if [[ -f "$JAEGER_MANIFEST" ]]; then
    kubectl delete -n "${NAMESPACE}" -f "${JAEGER_MANIFEST}" --ignore-not-found
  else
    kubectl delete deployment jaeger -n "${NAMESPACE}" --ignore-not-found
    kubectl delete service jaeger-collector -n "${NAMESPACE}" --ignore-not-found
  fi

  # Remove Tempo
  TEMPO_MANIFEST="${TRACING_DIR}/tempo.yaml"
  if [[ -f "$TEMPO_MANIFEST" ]]; then
    kubectl delete -n "${NAMESPACE}" -f "${TEMPO_MANIFEST}" --ignore-not-found
  fi

  log_success "OTel Collector, Jaeger and Tempo removed from namespace '${NAMESPACE}'."
}

### MAIN ###
main() {
  parse_args "$@"

  command -v kubectl &>/dev/null || fail "kubectl is required but not found in PATH"

  require_namespace

  if [[ "$ACTION" == "install" ]]; then
    install
  elif [[ "$ACTION" == "uninstall" ]]; then
    uninstall
  fi
}

main "$@"
