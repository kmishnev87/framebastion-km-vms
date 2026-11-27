#!/usr/bin/env sh
set -eu

GITHUB_REPO_DEFAULT="kmishnev87/framebastion-km-vms"
BRANCH_DEFAULT="main"
HTTP_PORT_DEFAULT="8088"
PROJECT_NAME_DEFAULT="km-vms"
TZ_DEFAULT="Asia/Yekaterinburg"

APP_DIR="${KM_VMS_APP_DIR:-}"
REPO_URL="${KM_VMS_REPO_URL:-}"
GITHUB_REPO="${KM_VMS_GITHUB_REPO:-$GITHUB_REPO_DEFAULT}"
BRANCH="${KM_VMS_BRANCH:-$BRANCH_DEFAULT}"
HTTP_PORT="${KM_VMS_HTTP_PORT:-$HTTP_PORT_DEFAULT}"
PROJECT_NAME="${KM_VMS_PROJECT_NAME:-$PROJECT_NAME_DEFAULT}"
SOURCE_DIR="${KM_VMS_SOURCE_DIR:-}"
DOCKER_COMPOSE_BIN="${KM_VMS_DOCKER_COMPOSE:-}"
GITHUB_TOKEN_FILE="${KM_VMS_GITHUB_TOKEN_FILE:-}"
GITHUB_TOKEN_ENV_NAME="${KM_VMS_GITHUB_TOKEN_ENV:-}"
GITHUB_PRIVATE="${KM_VMS_GITHUB_PRIVATE:-0}"
YES="${KM_VMS_YES:-0}"
DRY_RUN=0
APP_DIR_CREATED=0
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
REPO_URL_EXPLICIT=0
SOURCE_MODE="github-tarball"
SOURCE_COMMIT_SHA=""
SOURCE_PROVENANCE_KIND="github-tarball"
GITHUB_TOKEN=""
GITHUB_TOKEN_CONFIG=""
GITHUB_TOKEN_SOURCE="none"
INSTALL_IDENTITY_MODE="trusted_release"
INITIAL_SLOT_ID=""

usage() {
  cat <<'EOF'
KM VMS installer

Usage:
  sh scripts/install.sh --app-dir <path> [options]

Options:
  --app-dir <path>       Installation directory.
  --github-repo <repo>   GitHub repository as owner/name for tarball acquisition.
  --repo-url <url>       Generic Git URL fallback for git-based acquisition.
  --branch <branch>      Git branch/tag/ref. Default: main.
  --ref <ref>            Alias for --branch.
  --github-private       Require a GitHub token for source acquisition.
  --github-token-file    Read GitHub token from a local file.
  --github-token-env     Read GitHub token from the named environment variable.
  --http-port <port>     Host HTTP port for nginx. Default: 8088.
  --project-name <name>  Compose project/container prefix. Default: km-vms.
  --source-dir <path>    Development/testing mode: copy local product source.
  --yes                  Non-interactive confirmation.
  --dry-run              Validate inputs and print plan without writing.
  --help                 Show this help.

Environment equivalents:
  KM_VMS_APP_DIR, KM_VMS_GITHUB_REPO, KM_VMS_REPO_URL, KM_VMS_BRANCH,
  KM_VMS_GITHUB_PRIVATE=1, KM_VMS_GITHUB_TOKEN, KM_VMS_GITHUB_TOKEN_FILE,
  KM_VMS_GITHUB_TOKEN_ENV, KM_VMS_HTTP_PORT,
  KM_VMS_PROJECT_NAME, KM_VMS_SOURCE_DIR, KM_VMS_DOCKER_COMPOSE, KM_VMS_YES=1.
EOF
}

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

acquisition_fail() {
  printf 'ERROR: %s\n' "$*" >&2
  if [ "$APP_DIR_CREATED" = "1" ]; then
    printf 'No .env was generated and compose was not started. Safe cleanup for this failed run: rm -rf %s\n' "$APP_DIR" >&2
  else
    printf 'No .env was generated and compose was not started.\n' >&2
  fi
  exit 1
}

info() {
  printf '%s\n' "$*"
}

confirm() {
  prompt="$1"
  if [ "$YES" = "1" ]; then
    return 0
  fi
  printf '%s [y/N] ' "$prompt"
  read answer
  case "$answer" in
    y|Y|yes|YES) return 0 ;;
    *) fail "Cancelled." ;;
  esac
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --app-dir)
      [ "$#" -ge 2 ] || fail "--app-dir requires a value"
      APP_DIR="$2"
      shift 2
      ;;
    --repo-url)
      [ "$#" -ge 2 ] || fail "--repo-url requires a value"
      REPO_URL="$2"
      REPO_URL_EXPLICIT=1
      shift 2
      ;;
    --github-repo)
      [ "$#" -ge 2 ] || fail "--github-repo requires a value"
      GITHUB_REPO="$2"
      shift 2
      ;;
    --branch)
      [ "$#" -ge 2 ] || fail "--branch requires a value"
      BRANCH="$2"
      shift 2
      ;;
    --ref)
      [ "$#" -ge 2 ] || fail "--ref requires a value"
      BRANCH="$2"
      shift 2
      ;;
    --github-private)
      GITHUB_PRIVATE=1
      shift
      ;;
    --github-token-file)
      [ "$#" -ge 2 ] || fail "--github-token-file requires a value"
      GITHUB_TOKEN_FILE="$2"
      shift 2
      ;;
    --github-token-env)
      [ "$#" -ge 2 ] || fail "--github-token-env requires a value"
      GITHUB_TOKEN_ENV_NAME="$2"
      shift 2
      ;;
    --http-port)
      [ "$#" -ge 2 ] || fail "--http-port requires a value"
      HTTP_PORT="$2"
      shift 2
      ;;
    --project-name)
      [ "$#" -ge 2 ] || fail "--project-name requires a value"
      PROJECT_NAME="$2"
      shift 2
      ;;
    --source-dir)
      [ "$#" -ge 2 ] || fail "--source-dir requires a value"
      SOURCE_DIR="$2"
      shift 2
      ;;
    --yes)
      YES=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      fail "Unknown option: $1"
      ;;
  esac
done

normalize_path() {
  value="$1"
  case "$value" in
    /*) ;;
    *) value="$(pwd)/$value" ;;
  esac
  [ "$value" = "/" ] && {
    printf '/\n'
    return
  }
  parent=$(dirname "$value")
  base=$(basename "$value")
  if [ -d "$parent" ]; then
    parent_real=$(cd "$parent" && pwd -P)
  else
    parent_parent=$(dirname "$parent")
    parent_base=$(basename "$parent")
    [ -d "$parent_parent" ] || fail "Parent directory does not exist: $parent_parent"
    parent_real="$(cd "$parent_parent" && pwd -P)/$parent_base"
  fi
  if [ "$parent_real" = "/" ]; then
    printf '/%s\n' "$base"
  else
    printf '%s/%s\n' "$parent_real" "$base"
  fi
}

is_dangerous_app_dir() {
  case "$1" in
    /|/bin|/boot|/dev|/etc|/lib|/lib64|/proc|/run|/sbin|/sys|/usr|/var|/root) return 0 ;;
    /tmp) [ -n "$SOURCE_DIR" ] && return 1; return 0 ;;
    *) return 1 ;;
  esac
}

is_dangerous_source_dir() {
  case "$1" in
    /|/bin|/boot|/dev|/etc|/lib|/lib64|/proc|/run|/sbin|/sys|/usr|/var|/root|/tmp) return 0 ;;
    *) return 1 ;;
  esac
}

path_equal_or_nested() {
  parent="$1"
  child="$2"
  [ "$parent" = "$child" ] && return 0
  case "$child" in
    "$parent"/*) return 0 ;;
    *) return 1 ;;
  esac
}

km_vms_command_exists() {
  command -v "$1" >/dev/null 2>&1
}

load_compose_common() {
  helper=""
  if [ -f "$SCRIPT_DIR/km-vms-compose-common.sh" ]; then
    helper="$SCRIPT_DIR/km-vms-compose-common.sh"
  elif [ -n "$APP_DIR" ] && [ -f "$APP_DIR/scripts/km-vms-compose-common.sh" ]; then
    helper="$APP_DIR/scripts/km-vms-compose-common.sh"
  fi
  [ -n "$helper" ] || fail "km-vms-compose-common.sh was not found. Local installs must run from the unpacked repo; GitHub installs load it after source acquisition."
  # shellcheck disable=SC1090
  . "$helper"
}

apply_permission_policy() {
  gate="$APP_DIR/scripts/km-vms-permission-gate.sh"
  [ -f "$gate" ] || fail "Project acquisition is incomplete: scripts/km-vms-permission-gate.sh is missing."
  sh "$gate" --contract source --fix --app-dir "$APP_DIR" ||
    fail "Product-source permission hardening failed."
}

apply_stable_permission_policy() {
  contract="$1"
  gate="$APP_DIR/scripts/km-vms-permission-gate.sh"
  sh "$gate" --contract "$contract" --fix --app-dir "$APP_DIR" ||
    fail "Stable install permission contract failed: $contract"
}

validate_github_repo() {
  value="$(printf '%s' "$1" | tr -d '[:space:]')"
  printf '%s' "$value" | grep -Eq '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$' || fail "GitHub repo must be in owner/name format."
  printf '%s\n' "$value"
}

validate_ref() {
  value="$1"
  [ -n "$value" ] || fail "Git ref must not be empty."
  case "$value" in
    *[\;\|\&\`\>\<\(\)]*|*'$('*|*'$'*|*"	"*) fail "Git ref contains unsafe characters." ;;
  esac
}

validate_port() {
  port="$1"
  case "$port" in
    ''|*[!0-9]*) fail "HTTP port must be numeric: $port" ;;
  esac
  [ "$port" -ge 1 ] && [ "$port" -le 65535 ] || fail "HTTP port must be in 1..65535"
  if [ "$port" -lt 1024 ]; then
    confirm "Port $port is privileged and may require elevated host privileges. Continue?"
  fi
}

read_hidden() {
  prompt="$1"
  if ! [ -t 0 ]; then
    fail "$prompt requires an interactive terminal or a secure token env/file source."
  fi
  if km_vms_command_exists stty; then
    old_state=$(stty -g 2>/dev/null || true)
    printf '%s' "$prompt" >&2
    stty -echo 2>/dev/null || true
    IFS= read -r value || true
    stty "$old_state" 2>/dev/null || true
    printf '\n' >&2
  else
    printf '%s' "$prompt" >&2
    IFS= read -r value || true
  fi
  printf '%s' "$value"
}

load_github_token() {
  GITHUB_TOKEN=""
  GITHUB_TOKEN_SOURCE="none"
  if [ -n "${KM_VMS_GITHUB_TOKEN:-}" ]; then
    GITHUB_TOKEN="${KM_VMS_GITHUB_TOKEN}"
    GITHUB_TOKEN_SOURCE="env:KM_VMS_GITHUB_TOKEN"
  elif [ -n "$GITHUB_TOKEN_ENV_NAME" ]; then
    GITHUB_TOKEN=$(printenv "$GITHUB_TOKEN_ENV_NAME" 2>/dev/null || true)
    [ -n "$GITHUB_TOKEN" ] || fail "Environment variable for GitHub token is empty: $GITHUB_TOKEN_ENV_NAME"
    GITHUB_TOKEN_SOURCE="env:$GITHUB_TOKEN_ENV_NAME"
  elif [ -n "$GITHUB_TOKEN_FILE" ]; then
    [ -f "$GITHUB_TOKEN_FILE" ] || fail "GitHub token file does not exist: $GITHUB_TOKEN_FILE"
    GITHUB_TOKEN=$(tr -d '\r\n' < "$GITHUB_TOKEN_FILE")
    [ -n "$GITHUB_TOKEN" ] || fail "GitHub token file is empty: $GITHUB_TOKEN_FILE"
    GITHUB_TOKEN_SOURCE="file"
  elif [ "$GITHUB_PRIVATE" = "1" ]; then
    GITHUB_TOKEN=$(read_hidden 'GitHub token (repo read-only contents) > ')
    [ -n "$GITHUB_TOKEN" ] || fail "GitHub token is required for private repository install."
    GITHUB_TOKEN_SOURCE="interactive"
  fi
}

prepare_github_token_config() {
  [ -n "$GITHUB_TOKEN" ] || return 0
  km_vms_command_exists mktemp || fail "mktemp is required for secure GitHub token handling."
  GITHUB_TOKEN_CONFIG=$(mktemp "${TMPDIR:-/tmp}/km-vms-github-token.XXXXXX")
  chmod 600 "$GITHUB_TOKEN_CONFIG" 2>/dev/null || true
  {
    printf 'header = "Authorization: Bearer %s"\n' "$GITHUB_TOKEN"
    printf 'header = "Accept: application/vnd.github+json"\n'
    printf 'header = "X-GitHub-Api-Version: 2022-11-28"\n'
  } > "$GITHUB_TOKEN_CONFIG"
}

clear_github_token() {
  if [ "${1:-}" != "keep-value" ]; then
    GITHUB_TOKEN=""
    unset GITHUB_TOKEN
  fi
  if [ -n "$GITHUB_TOKEN_CONFIG" ] && [ -f "$GITHUB_TOKEN_CONFIG" ]; then
    rm -f "$GITHUB_TOKEN_CONFIG"
  fi
  GITHUB_TOKEN_CONFIG=""
}

require_download_client() {
  if km_vms_command_exists curl; then
    DOWNLOAD_CLIENT="curl"
    return 0
  fi
  if km_vms_command_exists wget; then
    DOWNLOAD_CLIENT="wget"
    return 0
  fi
  fail "curl or wget is required for GitHub tarball acquisition."
}

stop_download() {
  if [ -n "${DOWNLOAD_PID:-}" ]; then
    kill "$DOWNLOAD_PID" 2>/dev/null || true
    kill -KILL "$DOWNLOAD_PID" 2>/dev/null || true
    wait "$DOWNLOAD_PID" 2>/dev/null || true
    DOWNLOAD_PID=""
  fi
}

wait_download() {
  DOWNLOAD_PID="$1"
  monitored_output="$2"
  monitored_headers="$3"
  transfer_limit="$4"
  transfer_started=$(date +%s)
  last_growth="$transfer_started"
  previous_size=0
  timed_out=0
  while kill -0 "$DOWNLOAD_PID" 2>/dev/null; do
    transfer_now=$(date +%s)
    transfer_size=0
    if [ -f "$monitored_output" ]; then transfer_size=$(wc -c < "$monitored_output" | tr -d ' '); fi
    if [ "$transfer_size" -gt "$previous_size" ]; then last_growth="$transfer_now"; previous_size="$transfer_size"; fi
    if [ $((transfer_now - transfer_started)) -ge "$transfer_limit" ] ||
       [ $((transfer_now - last_growth)) -ge 60 ]; then
      timed_out=1
      stop_download
      break
    fi
    if command -v publish_download_progress >/dev/null 2>&1; then
      publish_download_progress "$monitored_headers" "$monitored_output"
    fi
    sleep 1
  done
  if [ "$timed_out" = "1" ]; then return 28; fi
  transfer_status=0
  wait "$DOWNLOAD_PID" || transfer_status=$?
  DOWNLOAD_PID=""
  return "$transfer_status"
}

http_download() {
  url="$1"
  output="$2"
  require_download_client
  if [ "$DOWNLOAD_CLIENT" = "curl" ]; then
    if [ -n "$GITHUB_TOKEN_CONFIG" ]; then
      curl -fsSL --connect-timeout 15 --max-time 900 --speed-limit 1 --speed-time 60 --retry 2 --retry-max-time 900 --config "$GITHUB_TOKEN_CONFIG" "$url" -o "$output" &
    else
      curl -fsSL --connect-timeout 15 --max-time 900 --speed-limit 1 --speed-time 60 --retry 2 --retry-max-time 900 "$url" -o "$output" &
    fi
    wait_download "$!" "$output" "" 900 && return 0
    rm -f "$output"
    return 1
  fi
  [ -z "$GITHUB_TOKEN_CONFIG" ] || fail "Private GitHub install requires curl for secure token handling."
  wget -qO "$output" "$url" &
  wait_download "$!" "$output" "" 900 && return 0
  rm -f "$output"
  return 1
}

github_api_text() {
  url="$1"
  require_download_client
  if [ "$DOWNLOAD_CLIENT" = "curl" ]; then
    if [ -n "$GITHUB_TOKEN_CONFIG" ]; then
      curl -fsSL --connect-timeout 15 --max-time 30 --retry 1 --retry-max-time 60 --config "$GITHUB_TOKEN_CONFIG" "$url"
    else
      curl -fsSL --connect-timeout 15 --max-time 30 --retry 1 --retry-max-time 60 "$url"
    fi
    return $?
  fi
  [ -z "$GITHUB_TOKEN_CONFIG" ] || fail "Private GitHub API calls require curl for secure token handling."
  metadata_output=$(mktemp "${TMPDIR:-/tmp}/km-vms-metadata.XXXXXX")
  wget -qO "$metadata_output" "$url" &
  metadata_status=0
  wait_download "$!" "$metadata_output" "" 60 || metadata_status=$?
  if [ "$metadata_status" = "0" ]; then cat "$metadata_output"; fi
  rm -f "$metadata_output"
  return "$metadata_status"
}

resolve_github_commit_sha() {
  payload=$(github_api_text "https://api.github.com/repos/$GITHUB_REPO/commits/$BRANCH" 2>/dev/null || true)
  SOURCE_COMMIT_SHA=$(printf '%s\n' "$payload" | sed -n 's/^[[:space:]]*"sha"[[:space:]]*:[[:space:]]*"\([0-9a-fA-F]\{40\}\)".*/\1/p' | head -n 1)
}

safe_extract_tarball() {
  archive="$1"
  destination="$2"
  km_vms_command_exists tar || fail "tar is required for GitHub tarball acquisition."
  km_vms_command_exists mktemp || fail "mktemp is required for tarball extraction."
  listing=$(mktemp "${TMPDIR:-/tmp}/km-vms-tar-list.XXXXXX")
  extract_dir=$(mktemp -d "${TMPDIR:-/tmp}/km-vms-extract.XXXXXX")
  tar -tzf "$archive" > "$listing" || acquisition_fail "Cannot inspect GitHub tarball."
  top=""
  while IFS= read -r entry; do
    [ -n "$entry" ] || continue
    case "$entry" in
      /*|../*|*/../*) acquisition_fail "Refusing unsafe tarball entry path." ;;
    esac
    entry_top=${entry%%/*}
    if [ -z "$top" ]; then
      top="$entry_top"
    elif [ "$entry_top" != "$top" ]; then
      acquisition_fail "GitHub tarball has multiple top-level roots."
    fi
  done < "$listing"
  [ -n "$top" ] || acquisition_fail "GitHub tarball is empty."
  tar -xzf "$archive" -C "$extract_dir" || acquisition_fail "Cannot extract GitHub tarball."
  [ -d "$extract_dir/$top" ] || acquisition_fail "GitHub tarball root is missing after extraction."
  (cd "$extract_dir/$top" && tar -cf - .) | (cd "$destination" && tar -xf -) || acquisition_fail "Cannot populate app dir from GitHub tarball."
  rm -f "$listing"
  rm -rf "$extract_dir"
}

port_busy() {
  port="$1"
  if km_vms_command_exists ss; then
    ss -ltn 2>/dev/null | grep -q "[.:]$port "
    return $?
  fi
  if km_vms_command_exists netstat; then
    netstat -ltn 2>/dev/null | grep -q "[.:]$port "
    return $?
  fi
  return 1
}

detect_compose() {
  km_vms_detect_compose "$DOCKER_COMPOSE_BIN" || fail "Docker Compose was not found. Checked KM_VMS_DOCKER_COMPOSE, PATH docker compose/docker-compose, and known NAS vendor paths."
}

compose_cmd() {
  km_vms_compose_cmd "$@"
}

check_docker() {
  detect_compose
  case "$COMPOSE_BIN" in
    */*)
      compose_bin_dir=$(dirname "$COMPOSE_BIN")
      if [ -x "$compose_bin_dir/docker" ]; then
        PATH="$compose_bin_dir:$PATH"
        export PATH
      fi
      ;;
  esac
  if km_vms_command_exists docker; then
    docker version >/dev/null 2>&1 || fail "Docker is not reachable for the current user."
    docker info >/dev/null 2>&1 || fail "Docker daemon is not reachable for the current user."
  elif [ "$COMPOSE_KIND" != "standalone" ]; then
    fail "Docker was not found. Install Docker before running this installer."
  fi
}

safe_project_name() {
  value="$1"
  [ -n "$value" ] || fail "Project name must not be empty."
  case "$value" in
    *[A-Z]*)
      fail "Project name must be lowercase. Use: $(printf '%s' "$value" | tr 'A-Z' 'a-z')"
      ;;
  esac
  if printf '%s' "$value" | grep -Eq '^[a-z][a-z0-9_-]*$'; then
      printf '%s\n' "$value"
      return 0
  fi
  fail "Project name must start with a lowercase letter and contain only lowercase letters, digits, dashes or underscores."
}

random_secret() {
  if km_vms_command_exists openssl; then
    openssl rand -hex 32
    return
  fi
  if [ -r /dev/urandom ] && km_vms_command_exists od; then
    od -An -N32 -tx1 /dev/urandom | tr -d ' \n'
    printf '\n'
    return
  fi
  fail "Cannot generate secure secrets: openssl or /dev/urandom+od is required."
}

write_env() {
  hardware_mode=${LIVE_HWACCEL_MODE:-auto}
  case "$hardware_mode" in
    auto|off|disabled|false|0|qsv|vaapi|nvenc|amf) ;;
    *) fail "LIVE_HWACCEL_MODE must be auto, off, or a supported hardware backend." ;;
  esac
  env_file="$APP_DIR/.env"
  [ ! -e "$env_file" ] || fail ".env already exists; refusing to overwrite: $env_file"
  archive_dir="$APP_DIR/data/archive"
  backup_dir="$APP_DIR/data/backups/db"
  mkdir -p "$archive_dir" "$backup_dir" "$APP_DIR/data/previews" "$APP_DIR/data/exports" "$APP_DIR/data/install-control"
  chmod 700 "$backup_dir" 2>/dev/null || true
  chmod 755 "$APP_DIR/data/previews" 2>/dev/null || true
  pg_secret=$(random_secret)
  jwt_secret=$(random_secret)
  enc_secret=$(random_secret)
  umask 077
  {
    printf 'TZ=%s\n' "$TZ_DEFAULT"
    printf 'POSTGRES_PASSWORD=%s\n' "$pg_secret"
    printf 'JWT_SECRET=%s\n' "$jwt_secret"
    printf 'ENCRYPTION_KEY=%s\n' "$enc_secret"
    printf 'SURVEILLANCE_ROOT=%s\n' "$archive_dir"
    printf 'KMVMS_HOST_DB_BACKUP_ROOT=%s\n' "$backup_dir"
    printf 'KMVMS_DB_BACKUP_ROOT=/storage/backups/db\n'
    printf 'STORAGE_INSTALL_CONTROL=%s\n' "$APP_DIR/data/install-control"
    printf 'HTTP_PORT=%s\n' "$HTTP_PORT"
    printf 'COMPOSE_PROJECT_NAME=%s\n' "$PROJECT_NAME"
    printf 'KM_VMS_CONTAINER_PREFIX=%s\n' "$PROJECT_NAME"
    printf 'KM_VMS_HOST_APP_DIR=%s\n' "$APP_DIR"
    printf 'NEXT_PUBLIC_API_BASE_URL=/api\n'
    printf 'LIVE_HWACCEL_MODE=%s\n' "$hardware_mode"
    printf 'LIVE_HWACCEL_BACKEND=auto\n'
    printf 'LIVE_HWACCEL_DEVICE=/dev/dri/renderD128\n'
    printf 'VIDEO_GID=44\n'
    printf 'RENDER_GID=109\n'
  } > "$env_file"
  chmod 600 "$env_file" 2>/dev/null || true
}

write_metadata() {
  metadata="$APP_DIR/.km-vms-install.json"
  created_at=$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || date)
  source_summary="$SOURCE_MODE"
  {
    printf '{\n'
    printf '  "app_dir": "%s",\n' "$APP_DIR"
    printf '  "project_name": "%s",\n' "$PROJECT_NAME"
    printf '  "http_port": "%s",\n' "$HTTP_PORT"
    printf '  "compose_command": "%s",\n' "$COMPOSE_KIND"
    printf '  "compose_bin": "%s",\n' "$COMPOSE_BIN"
    printf '  "created_at": "%s",\n' "$created_at"
    printf '  "source_mode": "%s",\n' "$source_summary"
    printf '  "setup_url": "http://localhost:%s/setup"\n' "$HTTP_PORT"
    printf '}\n'
  } > "$metadata"
}

write_source_provenance() {
  provenance="$APP_DIR/.km-vms-source.json"
  created_at=$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || date)
  {
    printf '{\n'
    printf '  "schema_version": 1,\n'
    printf '  "recorded_at": "%s",\n' "$created_at"
    printf '  "source_kind": "%s",\n' "$SOURCE_PROVENANCE_KIND"
    if [ "$SOURCE_PROVENANCE_KIND" = "github-tarball" ]; then
      printf '  "github_repo": "%s",\n' "$GITHUB_REPO"
      printf '  "ref": "%s",\n' "$BRANCH"
      if [ -n "$SOURCE_COMMIT_SHA" ]; then
        printf '  "commit_sha": "%s"\n' "$SOURCE_COMMIT_SHA"
      else
        printf '  "commit_sha": null\n'
      fi
    elif [ "$SOURCE_PROVENANCE_KIND" = "git-clone" ]; then
      printf '  "repo_url": "%s",\n' "$REPO_URL"
      printf '  "ref": "%s",\n' "$BRANCH"
      printf '  "commit_sha": null\n'
    else
      printf '  "source_dir": "%s",\n' "$SOURCE_DIR"
      printf '  "commit_sha": null\n'
    fi
    printf '}\n'
  } > "$provenance"
}

release_identity_python() {
  if km_vms_command_exists python3; then
    python3 "$@"
    return
  fi

  docker_bin=""
  if [ "${COMPOSE_KIND:-}" = "plugin" ]; then
    docker_bin="$COMPOSE_BIN"
  elif km_vms_command_exists docker; then
    docker_bin="$(command -v docker)"
  else
    compose_dir="$(dirname -- "$COMPOSE_BIN")"
    [ -x "$compose_dir/docker" ] && docker_bin="$compose_dir/docker"
  fi
  [ -n "$docker_bin" ] ||
    fail "python3 or the Docker CLI is required to build release identity metadata."

  "$docker_bin" run --rm --network none \
    -v "$APP_DIR:/km-vms:ro" \
    -w /km-vms \
    python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159 \
    python "$@"
}

write_release_identity() {
  identity="$APP_DIR/.km-vms-release.json"
  tmp_identity="$identity.tmp.$$"
  installed_at=$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || date)
  [ ! -d "$identity" ] || fail "Release identity path is a directory and cannot be mounted by Docker Compose: $identity"
  identity_builder="$APP_DIR/scripts/km-vms-release-identity.py"
  [ -f "$identity_builder" ] ||
    fail "Project acquisition is incomplete: scripts/km-vms-release-identity.py is missing."
  (
    cd "$APP_DIR"
    if [ "$INSTALL_IDENTITY_MODE" = "inventory_bound" ]; then
      release_identity_python \
        scripts/km-vms-release-identity.py \
        --descriptor release/km-vms-release.json \
        --installed-at "$installed_at" \
        --installed-by install \
        --metadata-status complete \
        --metadata-source initial_inventory_install \
        --identity-mode inventory_bound \
        --slot-kind initial_install_snapshot \
        --slot-id "$INITIAL_SLOT_ID"
    else
      release_identity_python \
        scripts/km-vms-release-identity.py \
        --descriptor release/km-vms-release.json \
        --commit "$SOURCE_COMMIT_SHA" \
        --installed-at "$installed_at" \
        --installed-by install \
        --metadata-status complete \
        --metadata-source official_install
    fi
  ) > "$tmp_identity" ||
    fail "Cannot write release identity."
  mv "$tmp_identity" "$identity"
}

release_descriptor_value() {
  key="$1"
  sed -n "s/^[[:space:]]*\"$key\"[[:space:]]*:[[:space:]]*\"\(.*\)\"[[:space:]]*,\{0,1\}[[:space:]]*$/\1/p" \
    "$APP_DIR/release/km-vms-release.json" | head -n 1
}

validate_source_dir() {
  [ -n "$SOURCE_DIR" ] || return 0
  is_dangerous_source_dir "$SOURCE_DIR" && fail "Refusing dangerous source dir: $SOURCE_DIR"
  path_equal_or_nested "$SOURCE_DIR" "$APP_DIR" && fail "APP_DIR must be outside SOURCE_DIR for --source-dir mode."
  path_equal_or_nested "$APP_DIR" "$SOURCE_DIR" && fail "SOURCE_DIR must be outside APP_DIR for --source-dir mode."
  [ -d "$SOURCE_DIR" ] || fail "Source directory does not exist: $SOURCE_DIR"
  [ -f "$SOURCE_DIR/docker-compose.yml" ] || fail "Source directory is not a KM VMS source tree: $SOURCE_DIR"
  [ -d "$SOURCE_DIR/apps/api" ] || fail "Source directory is missing apps/api: $SOURCE_DIR"
  [ -d "$SOURCE_DIR/apps/web" ] || fail "Source directory is missing apps/web: $SOURCE_DIR"
  [ -f "$SOURCE_DIR/deploy/nginx/default.conf" ] || fail "Source directory is missing deploy/nginx/default.conf: $SOURCE_DIR"
  km_vms_command_exists tar || fail "tar is required for --source-dir copy mode"
}

copy_source_dir() {
  SOURCE_MODE="source-dir"
  SOURCE_PROVENANCE_KIND="source-dir"
  info "Copying product source from --source-dir development/testing mode..."
  (
    cd "$SOURCE_DIR"
    tar \
      --exclude='./.git' --exclude='*/.git' \
      --exclude='./.env' --exclude='*/.env' \
      --exclude='./.env.*' --exclude='*/.env.*' \
      --exclude='./node_modules' --exclude='*/node_modules' \
      --exclude='./.next' --exclude='*/.next' \
      --exclude='./tmp' --exclude='./.agents' --exclude='./.codex' --exclude='./.playwright-mcp' \
      --exclude='./dist' --exclude='*/dist' \
      --exclude='./build' --exclude='*/build' \
      --exclude='./coverage' --exclude='*/coverage' \
      --exclude='./__pycache__' --exclude='*/__pycache__' \
      --exclude='*.pyc' --exclude='*.pyo' \
      --exclude='./logs' --exclude='*/logs' \
      --exclude='./log' --exclude='*/log' \
      --exclude='./data' --exclude='*/data' \
      --exclude='./archive' --exclude='*/archive' \
      --exclude='./archives' --exclude='*/archives' \
      --exclude='./recordings' --exclude='*/recordings' \
      --exclude='./videos' --exclude='*/videos' \
      --exclude='./service-artifacts' --exclude='*/service-artifacts' \
      --exclude='./service_artifacts' --exclude='*/service_artifacts' \
      --exclude='./Working folder' --exclude='*/Working folder' \
      --exclude='./Working' --exclude='*/Working' \
      --exclude='./Current Stage' --exclude='*/Current Stage' \
      --exclude='./Current' --exclude='*/Current' \
      --exclude='*.zip' --exclude='*.tar' --exclude='*.tar.gz' --exclude='*.tgz' --exclude='*.rar' --exclude='*.7z' \
      --exclude='*.key' --exclude='*.pem' --exclude='*.crt' --exclude='*.csr' \
      --exclude='./.ssh' --exclude='*/.ssh' \
      --exclude='id_rsa' --exclude='*/id_rsa' \
      --exclude='id_ed25519' --exclude='*/id_ed25519' \
      --exclude='*.p12' --exclude='*.pfx' \
      --exclude='*secret*' --exclude='*Secret*' --exclude='*SECRET*' \
      --exclude='*credential*' --exclude='*Credential*' --exclude='*CREDENTIAL*' \
      --exclude='./credentials' --exclude='*/credentials' \
      --exclude='./credential' --exclude='*/credential' \
      --exclude='./secrets' --exclude='*/secrets' \
      --exclude='./secret' --exclude='*/secret' \
      --exclude='./km-vms-stage1-*' --exclude='*/km-vms-stage1-*' \
      --exclude='./stage1_installer_*' --exclude='*/stage1_installer_*' \
      --exclude='./km-vms-stage1-0-1-*' --exclude='*/km-vms-stage1-0-1-*' \
      -cf - .
  ) | (cd "$APP_DIR" && tar -xf -) || acquisition_fail "Source-dir acquisition failed."
  # Two known public product files overlap the conservative runtime excludes.
  # Restore only these exact regular files; do not relax private-data filters.
  for product_file in .env.example apps/web/app/recordings/page.js; do
    if [ -L "$SOURCE_DIR/$product_file" ]; then
      acquisition_fail "Public product file must not be a symlink: $product_file"
    fi
    if [ -f "$SOURCE_DIR/$product_file" ]; then
      mkdir -p "$APP_DIR/$(dirname "$product_file")" || acquisition_fail "Cannot create product directory."
      cp "$SOURCE_DIR/$product_file" "$APP_DIR/$product_file" || acquisition_fail "Cannot copy public product file."
    fi
  done
}

clone_repo() {
  km_vms_command_exists git || fail "git is required for repository acquisition."
  SOURCE_MODE="git-clone"
  SOURCE_PROVENANCE_KIND="git-clone"
  git clone --branch "$BRANCH" "$REPO_URL" "$APP_DIR" || acquisition_fail "Repository acquisition failed."
}

acquire_github_tarball() {
  [ -n "$GITHUB_REPO" ] || fail "GitHub repo is required for tarball acquisition."
  GITHUB_REPO=$(validate_github_repo "$GITHUB_REPO")
  load_github_token
  prepare_github_token_config
  SOURCE_MODE="github-tarball"
  SOURCE_PROVENANCE_KIND="github-tarball"
  # Resolve the moving ref once, then fetch that exact commit. Otherwise a
  # branch advance during download can bind one tree to another tree's SHA.
  resolve_github_commit_sha
  case "$SOURCE_COMMIT_SHA" in
    *[!0-9a-fA-F]*|"")
      clear_github_token
      acquisition_fail "Cannot resolve the selected GitHub ref to an immutable commit."
      ;;
  esac
  if [ "${#SOURCE_COMMIT_SHA}" -ne 40 ]; then
    clear_github_token
    acquisition_fail "Cannot resolve the selected GitHub ref to an immutable commit."
  fi
  km_vms_command_exists mktemp || fail "mktemp is required for GitHub tarball acquisition."
  archive=$(mktemp "${TMPDIR:-/tmp}/km-vms-source.XXXXXX.tar.gz")
  tarball_url="https://api.github.com/repos/$GITHUB_REPO/tarball/$SOURCE_COMMIT_SHA"
  if ! http_download "$tarball_url" "$archive"; then
    clear_github_token
    acquisition_fail "GitHub tarball acquisition failed. If the repository is private, rerun with --github-private and a secure token source."
  fi
  safe_extract_tarball "$archive" "$APP_DIR"
  rm -f "$archive"
  clear_github_token keep-value
}

prepare_app_dir() {
  if [ -e "$APP_DIR" ]; then
    [ -d "$APP_DIR" ] || fail "App dir exists and is not a directory: $APP_DIR"
    if [ "$(find "$APP_DIR" -mindepth 1 -maxdepth 1 2>/dev/null | wc -l | tr -d ' ')" -gt 0 ]; then
      if [ -f "$APP_DIR/docker-compose.yml" ] && [ -d "$APP_DIR/apps/api" ]; then
        if [ -d "$APP_DIR/.git" ]; then
          dirty=$(cd "$APP_DIR" && git status --porcelain 2>/dev/null || true)
          [ -z "$dirty" ] || fail "Existing KM VMS repo has local changes; refusing to update."
        fi
        return 0
      fi
      fail "App dir is non-empty and is not recognized as a KM VMS install: $APP_DIR"
    fi
    return 0
  fi
  confirm "Create KM VMS app directory: $APP_DIR?"
  mkdir -p "$APP_DIR"
  APP_DIR_CREATED=1
}

probe_write() {
  probe="$APP_DIR/.km-vms-write-test.$$"
  printf 'ok\n' > "$probe" || fail "Cannot write to app dir: $APP_DIR"
  rm -f "$probe" || fail "Cannot remove write probe from app dir: $APP_DIR"
}

lan_hint() {
  if km_vms_command_exists hostname; then
    ip=$(hostname -I 2>/dev/null | awk '{print $1}' || true)
    if [ -n "$ip" ]; then
      printf 'LAN setup URL hint: http://%s:%s/setup\n' "$ip" "$HTTP_PORT"
      return
    fi
  fi
  info "LAN IP was not detected automatically. Open http://<NAS-IP>:$HTTP_PORT/setup manually."
}

print_plan() {
  info "KM VMS install plan"
  info "OS: $(uname -s 2>/dev/null || printf unknown)"
  info "Arch: $(uname -m 2>/dev/null || printf unknown)"
  info "User: $(id -un 2>/dev/null || printf unknown)"
  info "Compose: $COMPOSE_KIND via $COMPOSE_BIN"
  version=$(km_vms_compose_version || true)
  [ -n "$version" ] && info "Compose version: $version"
  info "App dir: $APP_DIR"
  info "HTTP port: $HTTP_PORT"
  info "Project name: $PROJECT_NAME"
  if [ -n "$SOURCE_DIR" ]; then
    info "Source mode: --source-dir development/testing copy"
  elif [ -n "$REPO_URL" ]; then
    info "Source mode: git clone from configured repo URL"
    info "Repo URL: $REPO_URL"
  else
    info "Source mode: GitHub tarball acquisition"
    info "GitHub repo: $GITHUB_REPO"
    info "Git ref: $BRANCH"
    if [ "$GITHUB_PRIVATE" = "1" ] || [ -n "${KM_VMS_GITHUB_TOKEN:-}" ] || [ -n "$GITHUB_TOKEN_FILE" ] || [ -n "$GITHUB_TOKEN_ENV_NAME" ]; then
      info "GitHub token mode: enabled via secure input path"
    else
      info "GitHub token mode: public/no token"
    fi
  fi
}

if [ -z "$APP_DIR" ]; then
  if [ "$YES" = "1" ] || [ "$DRY_RUN" = "1" ]; then
    fail "--app-dir or KM_VMS_APP_DIR is required in non-interactive/dry-run mode."
  fi
  [ -n "${HOME:-}" ] || fail "--app-dir is required when HOME is not set."
  APP_DIR="$HOME/km-vms"
fi

PROJECT_NAME=$(safe_project_name "$PROJECT_NAME")
[ -z "$GITHUB_REPO" ] || GITHUB_REPO=$(validate_github_repo "$GITHUB_REPO")
validate_ref "$BRANCH"
APP_DIR=$(normalize_path "$APP_DIR")
[ -n "$SOURCE_DIR" ] && SOURCE_DIR=$(normalize_path "$SOURCE_DIR")
is_dangerous_app_dir "$APP_DIR" && fail "Refusing dangerous app dir: $APP_DIR"
validate_port "$HTTP_PORT"
validate_source_dir

if port_busy "$HTTP_PORT"; then
  fail "HTTP port is already listening: $HTTP_PORT"
fi
if [ "$DRY_RUN" = "1" ]; then
  load_compose_common
  check_docker
  print_plan
  info "Dry-run complete. No files were written and compose was not started."
  exit 0
fi

trap 'stop_download; clear_github_token' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
prepare_app_dir
probe_write

if [ ! -f "$APP_DIR/docker-compose.yml" ]; then
  if [ -n "$SOURCE_DIR" ]; then
    copy_source_dir
  elif [ -n "$REPO_URL" ]; then
    clone_repo
  else
    acquire_github_tarball
  fi
fi

[ -f "$APP_DIR/docker-compose.yml" ] || fail "Project acquisition did not produce docker-compose.yml."
[ -f "$APP_DIR/deploy/nginx/default.conf" ] || fail "Project acquisition is incomplete: deploy/nginx/default.conf is missing."
[ -f "$APP_DIR/scripts/km-vms-storage-discovery.sh" ] || fail "Project acquisition is incomplete: scripts/km-vms-storage-discovery.sh is missing."
[ -f "$APP_DIR/scripts/km-vms-permission-gate.sh" ] || fail "Project acquisition is incomplete: scripts/km-vms-permission-gate.sh is missing."

apply_permission_policy
load_compose_common
check_docker
print_plan

write_env
write_metadata
write_source_provenance
[ -f "$APP_DIR/scripts/km-vms-release-slots.py" ] &&
  [ ! -L "$APP_DIR/scripts/km-vms-release-slots.py" ] ||
  fail "Project acquisition is incomplete: scripts/km-vms-release-slots.py is missing."
for slot_dir in \
  "$APP_DIR/data/update-control" \
  "$APP_DIR/data/update-runtime" \
  "$APP_DIR/data/update-runtime/slots" \
  "$APP_DIR/data/update-runtime/staging"; do
  if [ -e "$slot_dir" ] || [ -L "$slot_dir" ]; then
    [ -d "$slot_dir" ] && [ ! -L "$slot_dir" ] ||
      fail "Release-slot layout contains an unsafe path: $slot_dir"
  else
    mkdir "$slot_dir" ||
      fail "Cannot prepare the stable release-slot layout."
  fi
done
km_vms_command_exists python3 ||
  fail "python3 is required to materialize the canonical initial release slot."
request_id=$(python3 -c 'import uuid; print("terminal-" + uuid.uuid4().hex)') ||
  fail "Cannot create initial materialization request identity."
version=$(release_descriptor_value version)
[ -n "$version" ] || fail "Release descriptor version is unavailable."
if [ "$SOURCE_MODE" = "github-tarball" ] && [ -n "$SOURCE_COMMIT_SHA" ]; then
  INSTALL_IDENTITY_MODE="trusted_release"
else
  INSTALL_IDENTITY_MODE="inventory_bound"
  INITIAL_SLOT_ID=$(
    python3 -B "$APP_DIR/scripts/km-vms-release-slots.py" \
      prepare-initial-id --app-dir "$APP_DIR" |
      python3 -c 'import json,sys; print(json.load(sys.stdin)["slot_id"])'
  ) || fail "Cannot create durable initial slot identity."
fi
write_release_identity
apply_stable_permission_policy stable-prebootstrap
sh "$APP_DIR/scripts/km-vms-storage-discovery.sh" --app-dir "$APP_DIR" >/dev/null

# Trusted target preparation resolves the project through the stable bootstrap.
# Install that authority from the acquired, permission-checked source first;
# replace it with the finalized immutable source again after slot activation.
python3 -B "$APP_DIR/scripts/km-vms-bootstrap.py" \
  install-bundle --app-dir "$APP_DIR" --source-dir "$APP_DIR" >/dev/null ||
  fail "Cannot prepare the initial stable bootstrap bundle."

if [ "$INSTALL_IDENTITY_MODE" = "trusted_release" ]; then
  slot_output=$(
    KM_VMS_RELEASE_IMAGES_TOKEN="${GITHUB_TOKEN:-}" \
    KM_VMS_ALLOW_PREBOOTSTRAP_COMPOSE=1 \
    KM_VMS_DOCKER_COMPOSE="$COMPOSE_BIN" \
    KM_VMS_DOCKER_COMPOSE_KIND="$COMPOSE_KIND" \
    python3 -B "$APP_DIR/scripts/km-vms-update-helper-bridge.py" \
      prepare-target \
      --app-dir "$APP_DIR" \
      --target-source-dir "$APP_DIR" \
      --request-id "$request_id" \
      --trusted-commit "$SOURCE_COMMIT_SHA" \
      --declared-version "$version" \
      --project-name "$PROJECT_NAME"
  ) || fail "Trusted initial release slot could not be prepared."
  clear_github_token
  INITIAL_SLOT_ID=$(printf '%s\n' "$slot_output" | sed -n 's/^target_slot=//p' | tail -n 1)
else
  slot_output=$(
    KM_VMS_ALLOW_PREBOOTSTRAP_COMPOSE=1 \
    KM_VMS_DOCKER_COMPOSE="$COMPOSE_BIN" \
    KM_VMS_DOCKER_COMPOSE_KIND="$COMPOSE_KIND" \
    python3 -B "$APP_DIR/scripts/km-vms-update-helper-bridge.py" \
      prepare-initial \
      --app-dir "$APP_DIR" \
      --source-dir "$APP_DIR" \
      --request-id "$request_id" \
      --declared-version "$version" \
      --project-name "$PROJECT_NAME"
  ) || fail "Inventory-bound initial release slot could not be prepared."
  prepared_slot=$(printf '%s\n' "$slot_output" | sed -n 's/^initial_slot=//p' | tail -n 1)
  [ "$prepared_slot" = "$INITIAL_SLOT_ID" ] ||
    fail "Prepared initial slot identity is contradictory."
fi

python3 -B "$APP_DIR/scripts/km-vms-release-slots.py" \
  switch-active --app-dir "$APP_DIR" --slot-id "$INITIAL_SLOT_ID" >/dev/null ||
  fail "Cannot activate the initial release slot."
PRODUCT_SOURCE=$(km_vms_resolve_product_source "$APP_DIR")
python3 -B "$PRODUCT_SOURCE/scripts/km-vms-bootstrap.py" \
  install-bundle --app-dir "$APP_DIR" --source-dir "$PRODUCT_SOURCE" >/dev/null ||
  fail "Cannot install the stable bootstrap bundle."
KM_VMS_DOCKER_COMPOSE="$COMPOSE_BIN" \
KM_VMS_DOCKER_COMPOSE_KIND="$COMPOSE_KIND" \
python3 -B "$PRODUCT_SOURCE/scripts/km-vms-update-helper-bridge.py" \
  publish-installed-projection \
  --app-dir "$APP_DIR" \
  --project-name "$PROJECT_NAME" >/dev/null ||
  fail "Cannot publish installed-slot evidence."
apply_stable_permission_policy stable-runtime

(
  cd "$APP_DIR"
  km_vms_compose_for_source "$APP_DIR" "$PRODUCT_SOURCE" config >/dev/null
)

(
  cd "$APP_DIR"
  km_vms_compose_for_source "$APP_DIR" "$PRODUCT_SOURCE" up -d --no-build
)

python3 -B "$APP_DIR/data/update-runtime/bootstrap/current/km-vms-bootstrap.py" \
  reconcile-policies --app-dir "$APP_DIR" --project-name "$PROJECT_NAME" >/dev/null ||
  fail "Container restart policies did not converge."

info "KM VMS setup mode is starting."
info "Local setup URL: http://localhost:$HTTP_PORT/setup"
lan_hint
info "Next step: open the setup URL and create the first owner account."
info "Safe restart after setup: sh $APP_DIR/data/update-runtime/bootstrap/current/km-vms-restart.sh --app-dir $APP_DIR"
info "Terminal update: sh $APP_DIR/data/update-runtime/bootstrap/current/km-vms-update-launcher.sh --app-dir $APP_DIR --branch vX.Y.Z --yes"
