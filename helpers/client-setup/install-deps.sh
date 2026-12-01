#!/usr/bin/env bash
# -*- indent-tabs-mode: nil; tab-width: 2; sh-indentation: 2; -*-

set -euo pipefail

########################################
# Component versions
########################################
# Helm version
HELM_VER="v3.19.0"
# Kustomize version
KUSTOMIZE_VERSION="v5.7.1"
# chart-testing version
CT_VERSION="3.14.0"

########################################
#  Usage function
########################################
show_usage() {
  cat << EOF
Usage: $0 [OPTIONS]

Install essential tools for llm-d deployment.

OPTIONS:
  --dev     Install additional development tools (chart-testing)
  -h, --help     Show this help message and exit

EXAMPLES:
  $0             Install basic tools only
  $0 --dev       Install basic tools + development tools
  $0 --help      Show this help message

TOOLS INSTALLED:
  Basic tools:
    - git, curl, tar (system packages)
    - yq (YAML processor)
    - kubectl (Kubernetes CLI)
    - helm (Helm package manager)
    - kustomize
    - gh (GitHub CLI; only if missing — used to fetch release
      manifests, see guides/recipes/apply-release-manifest.sh)

  Development tools (with --dev):
    - chart-testing (Helm chart testing tool)

EOF
}

########################################
#  Parse command line arguments
########################################
DEV_MODE=false
for arg in "$@"; do
  case $arg in
    --dev)
      DEV_MODE=true
      ;;
    -h|--help)
      show_usage
      exit 0
      ;;
    *)
      echo "Unknown option: $arg"
      echo "Use --help for usage information."
      exit 1
      ;;
  esac
done

########################################
#  Helper: detect current OS / ARCH
########################################
OS=$(uname | tr '[:upper:]' '[:lower:]')
ARCH=$(uname -m)
case "$ARCH" in
  arm64|aarch64) ARCH="arm64" ;;
  x86_64) ARCH="amd64" ;;
  *) echo "Unsupported architecture: $ARCH"; exit 1 ;;
esac

########################################
#  Helper: install a package via the
#  best available package manager
########################################
install_pkg() {
  PKG="$1"
  if [[ "$OS" == "linux" ]]; then
    if command -v apt &> /dev/null; then
      sudo apt-get install -y "$PKG"
    elif command -v dnf &> /dev/null; then
      sudo dnf install -y "$PKG"
    elif command -v yum &> /dev/null; then
      sudo yum install -y "$PKG"
    else
      echo "Unsupported Linux distro (no apt, dnf, or yum).";
      exit 1
    fi
  elif [[ "$OS" == "darwin" ]]; then
    if command -v brew &> /dev/null; then
      brew install "$PKG"
    else
      echo "Homebrew not found. Please install Homebrew or add manual install logic.";
      exit 1
    fi
  else
    echo "Unsupported OS: $OS";
    exit 1
  fi
}

########################################
# Helper: install binary from a URL
########################################
install_binary() {
  local url="$1"
  local bin_name="$2"
  local tmp_dir
  tmp_dir=$(mktemp -d)
  # Cleanup the temp directory on function return
  trap 'rm -rf -- "$tmp_dir"' RETURN

  echo "Installing ${bin_name}..."
  curl -fsSL --retry 3 --retry-delay 5 -o "${tmp_dir}/${bin_name}" "${url}"
  sudo install -m 0755 "${tmp_dir}/${bin_name}" "/usr/local/bin/${bin_name}"
}

########################################
# Helper: install binary from a tar.gz URL
########################################
install_from_tarball() {
  local url="$1"
  local bin_in_archive="$2"
  local bin_name="${3:-$bin_in_archive}"
  local tmp_dir
  tmp_dir=$(mktemp -d)
  # Cleanup the temp directory on function return
  trap 'rm -rf -- "$tmp_dir"' RETURN

  echo "Installing ${bin_name}..."
  curl -fsSL --retry 3 --retry-delay 5 -o "${tmp_dir}/archive.tar.gz" "${url}"
  tar -xzf "${tmp_dir}/archive.tar.gz" -C "${tmp_dir}"
  sudo install -m 0755 "${tmp_dir}/${bin_in_archive}" "/usr/local/bin/${bin_name}"
}

########################################
# Helper: install the gh binary from a
# GitHub CLI macOS .zip release asset
########################################
install_gh_zip() {
  local url="$1"
  local version="$2"
  local tmp_dir
  tmp_dir=$(mktemp -d)
  trap 'rm -rf -- "$tmp_dir"' RETURN

  echo "Installing gh from ${url}..."
  curl -fsSL --retry 3 --retry-delay 5 -o "${tmp_dir}/gh.zip" "${url}"
  unzip -q "${tmp_dir}/gh.zip" -d "${tmp_dir}"
  sudo install -m 0755 "${tmp_dir}/gh_${version}_macOS_${ARCH}/bin/gh" "/usr/local/bin/gh"
}

########################################
#  Base utilities
########################################
for pkg in git curl tar; do
  if ! command -v "$pkg" &> /dev/null; then
    install_pkg "$pkg"
  fi
done

########################################
#  yq (v4+)
########################################
if ! command -v yq &> /dev/null; then
  YQ_URL="https://github.com/mikefarah/yq/releases/latest/download/yq_${OS}_${ARCH}"
  install_binary "${YQ_URL}" "yq"
fi

if ! yq --version 2>&1 | grep -q 'mikefarah'; then
  echo "Detected yq is not mikefarah’s yq. Please uninstall your current yq and re-run this script."
  exit 1
fi
########################################
#  kubectl
########################################
if ! command -v kubectl &> /dev/null; then
  # Kubernetes version (latest stable)
  KUBE_VERSION=$(curl -sL https://dl.k8s.io/release/stable.txt)
  K8S_URL="https://dl.k8s.io/release/${KUBE_VERSION}/bin/${OS}/${ARCH}/kubectl"
  install_binary "${K8S_URL}" "kubectl"
fi

########################################
#  Helm
########################################
if ! command -v helm &> /dev/null; then
  TARBALL="helm-${HELM_VER}-${OS}-${ARCH}.tar.gz"
  HELM_URL="https://get.helm.sh/${TARBALL}"
  install_from_tarball "${HELM_URL}" "${OS}-${ARCH}/helm" "helm"
fi


########################################
#  kustomize
########################################
if ! command -v kustomize &> /dev/null; then
  ARCHIVE="kustomize_${KUSTOMIZE_VERSION}_${OS}_${ARCH}.tar.gz"
  KUSTOMIZE_URL="https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize%2F${KUSTOMIZE_VERSION}/${ARCHIVE}"
  install_from_tarball "${KUSTOMIZE_URL}" "kustomize"
fi

########################################
#  gh (GitHub CLI, optional)
########################################
# Used by guides/recipes/apply-release-manifest.sh to fetch GitHub release
# manifests (avoids 618 jwt:expired failures on releases/latest/download
# redirects). Skipped when gh is already present (e.g. GitHub-hosted runners,
# where it is preinstalled). Authentication comes from the GH_TOKEN env var
# set by CI; no `gh auth login` is needed. Best-effort: a failed install is
# logged and skipped, since manifest installs have a curl fallback.
if ! command -v gh &> /dev/null; then
  # Best-effort metadata lookup: api.github.com rate-limits (HTTP 403)
  # unauthenticated requests, and under `set -e`/`pipefail` an aborted curl
  # here would take down all of client setup. `|| true` keeps this optional.
  GH_VERSION=$(curl -fsSL --retry 3 --retry-delay 5 https://api.github.com/repos/cli/cli/releases/latest \
    | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p' || true)
  if [[ -z "$GH_VERSION" ]]; then
    echo "Could not resolve latest gh version; skipping gh install."
  else
    GH_VER_NUM=${GH_VERSION#v}
    if [[ "$OS" == "darwin" ]]; then
      # GitHub CLI ships macOS builds as .zip (binary at
      # gh_<ver>_macOS_<arch>/bin/gh), not the .tar.gz Linux uses.
      if ! install_gh_zip "https://github.com/cli/cli/releases/download/${GH_VERSION}/gh_${GH_VER_NUM}_macOS_${ARCH}.zip" "$GH_VER_NUM"; then
        echo "gh install failed; continuing (manifest installs fall back to curl)."
      fi
    else
      # The tarball extracts to gh_<version>_<os>_<arch>/bin/gh (GoReleaser
      # archive name template), not gh_<version>/bin/gh.
      if ! install_from_tarball "https://github.com/cli/cli/releases/download/${GH_VERSION}/gh_${GH_VER_NUM}_${OS}_${ARCH}.tar.gz" "gh_${GH_VER_NUM}_${OS}_${ARCH}/bin/gh" "gh"; then
        echo "gh install failed; continuing (manifest installs fall back to curl)."
      fi
    fi
  fi
fi

########################################
#  chart-testing (dev mode only)
########################################
if [[ "$DEV_MODE" == true ]]; then
  if ! command -v ct &> /dev/null; then
    ARCHIVE="chart-testing_${CT_VERSION}_${OS}_${ARCH}.tar.gz"
    CT_URL="https://github.com/helm/chart-testing/releases/download/v${CT_VERSION}/${ARCHIVE}"
    install_from_tarball "${CT_URL}" "ct"
  fi
fi

echo "✅ All tools installed successfully."
