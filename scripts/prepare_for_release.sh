#!/usr/bin/env bash
# Prepare the guides and docs for a release (or restore them for main).
#
# Rewrites every occurrence of:
#   export BRANCH=<value>
#   export branch="<value>"
# in tracked markdown/yaml files under docs/ and guides/, preserving indentation,
# quoting and trailing comments, and runs `scripts/guide.py set-branch` so
# `env.static.BRANCH` in guide.yaml and generated README.md blocks stay in sync.
#
# Also rewrites the defaults of GATEWAY_API_VERSION, GAIE_VERSION,
# ROUTER_RELEASE_VERSION, ROUTER_CHART_VERSION, ROUTER_EPP_VERSION and
# ROUTER_COORDINATOR_VERSION and LWS_VERSION (see guides/env.sh): release-X.Y
# pins them to concrete upstream releases, main restores the floating defaults.
# Release runs require curl, oras and skopeo; updating guide.yaml-backed guides
# requires uv (for ./scripts/guide.py) or python3 with PyYAML.
#
# Runs on bash 3.2 and later with either GNU or BSD userland, so it works on
# Linux and on macOS without GNU coreutils.
#
# Usage: scripts/prepare_for_release.sh <release-name>
#   e.g. scripts/prepare_for_release.sh release-0.10
#        scripts/prepare_for_release.sh main
set -Eeuo pipefail

if [[ $# -ne 1 || -z "$1" ]]; then
  echo "Usage: $0 <release-name>  (e.g. release-0.10, main)" >&2
  exit 1
fi

RELEASE="$1"
if [[ "${RELEASE}" != "main" && ! "${RELEASE}" =~ ^release-[0-9]+\.[0-9]+$ ]]; then
  echo "Error: invalid release name '${RELEASE}': expected 'main' or 'release-<major>.<minor>' (e.g. release-0.10)" >&2
  exit 1
fi

REPO_ROOT=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
cd "${REPO_ROOT}"

GH_CURL=(curl -fsSL ${GITHUB_TOKEN:+-H "Authorization: Bearer ${GITHUB_TOKEN}"})

# sed_inplace <file> <sed-argument>...
# Applies extended-regexp <sed-argument>s to <file> in place.
#
# `sed -i` is not portable: GNU sed takes an optional suffix attached to the
# flag, while BSD sed requires a separate argument, so `sed -i -E` on macOS
# consumes "-E" as the backup suffix and then runs without extended regexps.
# A temporary file behaves the same everywhere, and writing it back with `cat`
# keeps the original file's permissions and inode.
sed_inplace() {
  local file="$1" tmp status=0
  shift
  tmp=$(mktemp "${TMPDIR:-/tmp}/prepare_for_release.XXXXXX") || return 1
  if sed -E "$@" "${file}" >"${tmp}"; then
    cat "${tmp}" >"${file}" || status=1
  else
    status=1
  fi
  rm -f "${tmp}"
  return "${status}"
}

# read_into <array-name> — reads stdin into <array-name>, one element per line,
# skipping blanks. `mapfile` would be clearer but is bash 4.0 and later, and
# macOS ships bash 3.2.
read_into() {
  local name="$1" line
  eval "${name}=()"
  while IFS= read -r line; do
    [[ -n "${line}" ]] || continue
    eval "${name}+=(\"\${line}\")"
  done
}

# latest_release <github-repo>
# Prints the tag of the latest release of <github-repo>.
latest_release() {
  local tag
  tag=$("${GH_CURL[@]}" "https://api.github.com/repos/$1/releases/latest" \
    | sed -nE 's/^[[:space:]]*"tag_name":[[:space:]]*"([^"]+)".*/\1/p')
  if [[ ! "${tag}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+ ]]; then
    echo "Error: could not determine latest $1 release (got '${tag}')" >&2
    return 1
  fi
  printf '%s\n' "${tag}"
}

# match_tag <release-X.Y> <tags>
# Prints the newest stable vX.Y.Z tag from the newline-separated <tags>.
# Every candidate shares the vX.Y prefix, so ordering by the numeric patch
# field is enough and avoids `sort -V`, which is a GNU extension.
match_tag() {
  local version="${1#release-}" tag
  tag=$(grep -E "^v${version//./\\.}\.[0-9]+$" <<<"$2" | sort -t. -k3,3n | tail -n1 || true)
  [[ -n "${tag}" ]] && printf '%s\n' "${tag}"
}

# matching_release <github-repo> <release-name>
# Prints the release tag of <github-repo> matching <release-name> (see match_tag).
matching_release() {
  local repo="$1" name="$2" tags
  if ! tags=$("${GH_CURL[@]}" "https://api.github.com/repos/${repo}/releases?per_page=100"); then
    echo "Error: could not list releases of ${repo}" >&2
    return 1
  fi
  tags=$(sed -nE 's/^[[:space:]]*"tag_name":[[:space:]]*"([^"]+)".*/\1/p' <<<"${tags}")
  match_tag "${name}" "${tags}" || {
    echo "Error: no ${repo} release matches '${name}'" >&2
    return 1
  }
}

# matching_chart <oci-repo> <release-name>
# Prints the tag of the OCI chart <oci-repo> matching <release-name>
# (see match_tag).
matching_chart() {
  local repo="$1" name="$2" tags
  if ! tags=$(oras repo tags "${repo}"); then
    echo "Error: could not list tags of ${repo}" >&2
    return 1
  fi
  match_tag "${name}" "${tags}" || {
    echo "Error: no oci://${repo} chart version matches '${name}'" >&2
    return 1
  }
}

# matching_image <image-repo> <release-name>
# Prints the tag of the container image <image-repo> matching <release-name>
# (see match_tag).
matching_image() {
  local repo="$1" name="$2" tags
  if ! tags=$(skopeo list-tags "docker://${repo}"); then
    echo "Error: could not list tags of ${repo}" >&2
    return 1
  fi
  tags=$(sed -nE 's/^[[:space:]]*"([^"]+)",?$/\1/p' <<<"${tags}")
  match_tag "${name}" "${tags}" || {
    echo "Error: no ${repo} image tag matches '${name}'" >&2
    return 1
  }
}

# pin_files <VAR_NAME>
# Prints the tracked files containing
#   export <VAR_NAME>=${<VAR_NAME>:-<value>}
# -z/-0 keeps the list NUL-separated, which every xargs supports and which
# avoids GNU xargs's -r.
pin_files() {
  git ls-files -z | xargs -0 grep -lE "^[[:space:]]*export $1=\\\$\\{$1:-" || true
}

# pin_version <VAR_NAME> <value>
# Rewrites every tracked
#   export <VAR_NAME>=${<VAR_NAME>:-<old>}
# so the default becomes <value>.
pin_version() {
  local var="$1" tag="$2" f
  local -a files
  read_into files < <(pin_files "${var}")
  for f in ${files[@]+"${files[@]}"}; do
    sed_inplace "$f" -e "s/^([[:space:]]*export ${var}=\\\$\\{${var}:-)[^}]*\}/\1${tag}}/"
  done
  echo "Pinned ${var} to '${tag}' in:"
  if [[ ${#files[@]} -gt 0 ]]; then
    printf '  %s\n' "${files[@]}"
  fi
}

### Phase 1: resolve every version and check every target exists.
# Nothing is modified until all of these succeed.
# For release branches, pin CRD, router, router chart and EPP image versions to
# concrete upstream releases instead of resolving "latest" at install time.
# main restores the floating defaults: "latest" releases, the v0 chart and the
# main EPP image.
abort() {
  echo "Error: $1; no files were modified." >&2
  exit 1
}

# PIN_VARS and PIN_VALUES are index-aligned. An associative array would say this
# better but is bash 4.0 and later; the length check below guards the pairing.
PIN_VARS=(GATEWAY_API_VERSION GAIE_VERSION ROUTER_RELEASE_VERSION ROUTER_CHART_VERSION ROUTER_EPP_VERSION
          ROUTER_COORDINATOR_VERSION LWS_VERSION)
if [[ "${RELEASE}" != "main" ]]; then
  GATEWAY_API_TAG=$(latest_release kubernetes-sigs/gateway-api) \
    || abort "could not resolve GATEWAY_API_VERSION"
  GAIE_TAG=$(latest_release kubernetes-sigs/gateway-api-inference-extension) \
    || abort "could not resolve GAIE_VERSION"
  ROUTER_RELEASE_TAG=$(matching_release llm-d/llm-d-router "${RELEASE}") \
    || abort "could not resolve ROUTER_RELEASE_VERSION"
  ROUTER_CHART_TAG=$(matching_chart ghcr.io/llm-d/charts/llm-d-router-standalone "${RELEASE}") \
    || abort "could not resolve ROUTER_CHART_VERSION"
  ROUTER_EPP_TAG=$(matching_image ghcr.io/llm-d/llm-d-router-endpoint-picker "${RELEASE}") \
    || abort "could not resolve ROUTER_EPP_VERSION"
  ROUTER_COORDINATOR_TAG=$(matching_image ghcr.io/llm-d/llm-d-router-coordinator "${RELEASE}") \
    || abort "could not resolve ROUTER_COORDINATOR_VERSION"
  # LeaderWorkerSet versions independently of llm-d, so there is no llm-d
  # release-X.Y to match against its tags: take its newest release, as
  # GATEWAY_API_VERSION and GAIE_VERSION do. The value names a Helm chart
  # version (helm pull --version), which is bare semver, so drop the tag's "v".
  LWS_TAG=$(latest_release kubernetes-sigs/lws) \
    || abort "could not resolve LWS_VERSION"
  LWS_TAG="${LWS_TAG#v}"
  PIN_VALUES=("${GATEWAY_API_TAG}" "${GAIE_TAG}" "${ROUTER_RELEASE_TAG}" "${ROUTER_CHART_TAG}" "${ROUTER_EPP_TAG}"
              "${ROUTER_COORDINATOR_TAG}"
              "${LWS_TAG}")
else
  # LWS_VERSION has no floating form: guides/env.sh's own default is a concrete
  # chart version, so main restores that literal.
  PIN_VALUES=(latest latest latest v0 main main 1.0.0)
fi

[[ ${#PIN_VARS[@]} -eq ${#PIN_VALUES[@]} ]] \
  || abort "internal error: ${#PIN_VARS[@]} pinned variables but ${#PIN_VALUES[@]} values"

for var in "${PIN_VARS[@]}"; do
  [[ -n "$(pin_files "${var}")" ]] \
    || abort "no tracked file contains 'export ${var}=\${${var}:-...}'"
done

read_into GUIDE_YAMLS < <(git ls-files -- 'guides/**/guide.yaml' || true)
GUIDE_DIRS=()
for gy in ${GUIDE_YAMLS[@]+"${GUIDE_YAMLS[@]}"}; do
  d="${gy%/guide.yaml}"
  if git ls-files --error-unmatch -- "${d}/README.md" >/dev/null 2>&1; then
    GUIDE_DIRS+=("${d}")
  fi
done

GUIDE_CMD=()
if [[ ${#GUIDE_DIRS[@]} -gt 0 ]]; then
  if command -v uv >/dev/null 2>&1 && ./scripts/guide.py --help >/dev/null 2>&1; then
    GUIDE_CMD=(./scripts/guide.py)
  elif command -v python3 >/dev/null 2>&1 && python3 -c 'import yaml' >/dev/null 2>&1; then
    GUIDE_CMD=(python3 scripts/guide.py)
  else
    abort "scripts/guide.py requires uv or python3 with PyYAML"
  fi
fi

### Phase 2: apply the changes.
for i in "${!PIN_VARS[@]}"; do
  pin_version "${PIN_VARS[$i]}" "${PIN_VALUES[$i]}"
done

# Escape '/' and '&' for use in the sed replacement.
ESCAPED=$(printf '%s' "${RELEASE}" | sed -e 's/[\/&]/\\&/g')

read_into FILES < <(git ls-files -z -- 'docs/*.md' 'guides/*.md' 'guides/*.yaml' 'guides/*.yml' \
  | xargs -0 grep -lE 'export (BRANCH=|branch=")' || true)

if [[ ${#FILES[@]} -eq 0 && ${#GUIDE_DIRS[@]} -eq 0 ]]; then
  echo "No branch entries found."
  exit 0
fi

for f in ${FILES[@]+"${FILES[@]}"}; do
  sed_inplace "$f" \
    -e "s/^([[:space:]]*export BRANCH=)[^[:space:]#]+/\1${ESCAPED}/" \
    -e "s/^([[:space:]]*export branch=\")[^\"]*\"/\1${ESCAPED}\"/"
done

# Pin env.static.BRANCH (and export BRANCH=) in tracked guide.yaml files and
# re-render their READMEs so generated marker blocks match guide.yaml.
if [[ ${#GUIDE_DIRS[@]} -gt 0 ]]; then
  "${GUIDE_CMD[@]}" set-branch "${RELEASE}" "${GUIDE_DIRS[@]}" >/dev/null
fi

echo "Updated branch to '${RELEASE}' in:"
git diff --name-only -- ${FILES[@]+"${FILES[@]}"} ${GUIDE_DIRS[@]+"${GUIDE_DIRS[@]}"} | sed 's/^/  /'
