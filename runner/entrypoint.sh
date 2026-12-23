#!/usr/bin/env bash
# Registers one ephemeral runner (for an org, or for one repository), runs exactly one job, then exits.
# The container's restart policy brings it back clean for the next job.
set -euo pipefail

log() { echo "[entrypoint] $*"; }
fail() { log "ERROR: $*"; sleep 30; exit 1; }   # sleep so a bad config does not hammer the GitHub API

# GITHUB_REPO (owner/name) registers the runner for that repository only. It is the only way to serve a repository
# under a personal account, which has no org-level runners. Otherwise GITHUB_ORG registers it for the whole org.
GITHUB_ORG="${GITHUB_ORG:-}"
GITHUB_REPO="${GITHUB_REPO:-}"
if [ -n "$GITHUB_REPO" ]; then
  [ -z "$GITHUB_ORG" ] || fail "set GITHUB_ORG or GITHUB_REPO, not both"
  [[ "$GITHUB_REPO" =~ ^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$ ]] || fail "GITHUB_REPO must look like owner/name"
  SCOPE_PATH="repos/${GITHUB_REPO}"
  SCOPE_URL="https://github.com/${GITHUB_REPO}"
  SCOPE_NAME="${GITHUB_REPO##*/}"
else
  [ -n "$GITHUB_ORG" ] || fail "set GITHUB_ORG, or GITHUB_REPO for one repository"
  SCOPE_PATH="orgs/${GITHUB_ORG}"
  SCOPE_URL="https://github.com/${GITHUB_ORG}"
  SCOPE_NAME="$GITHUB_ORG"
fi
API="${GITHUB_API_URL:-https://api.github.com}"
case "$(uname -m)" in aarch64|arm64) ARCH=arm64 ;; *) ARCH=x64 ;; esac
RUNNER_KIND="${RUNNER_KIND:-full}"
# The CPU type is in the default name, so an ARM and an x86 server can run side by side during a move.
RUNNER_NAME="${RUNNER_NAME:-${SCOPE_NAME}-${RUNNER_KIND}-${ARCH}-1}"
RUNNER_LABELS="${RUNNER_LABELS:-udooh-${RUNNER_KIND}}"
RUNNER_GROUP="${RUNNER_GROUP:-Default}"
PRUNE_AT_PERCENT="${PRUNE_AT_PERCENT:-75}"
DOCKER_ENABLED="${DOCKER_ENABLED:-true}"

b64url() { openssl base64 -A | tr '+/' '-_' | tr -d '='; }

# Prints a token that can call the runner API: a GitHub App installation token, or the PAT.
api_token() {
  if [ -n "${GITHUB_APP_ID:-}" ] && [ -n "${GITHUB_APP_PRIVATE_KEY_B64:-}" ]; then
    local key now header payload sig jwt inst
    key="$(mktemp)"
    printf '%s' "$GITHUB_APP_PRIVATE_KEY_B64" | base64 -d > "$key"
    now="$(date +%s)"
    header="$(printf '{"alg":"RS256","typ":"JWT"}' | b64url)"
    payload="$(printf '{"iat":%d,"exp":%d,"iss":"%s"}' "$((now - 60))" "$((now + 540))" "$GITHUB_APP_ID" | b64url)"
    sig="$(printf '%s.%s' "$header" "$payload" | openssl dgst -sha256 -sign "$key" -binary | b64url)"
    rm -f "$key"
    jwt="${header}.${payload}.${sig}"
    inst="${GITHUB_APP_INSTALLATION_ID:-}"
    if [ -z "$inst" ]; then
      inst="$(curl -fsS -H "Authorization: Bearer ${jwt}" -H "Accept: application/vnd.github+json" \
        "${API}/${SCOPE_PATH}/installation" | jq -r .id)"
    fi
    curl -fsS -X POST -H "Authorization: Bearer ${jwt}" -H "Accept: application/vnd.github+json" \
      "${API}/app/installations/${inst}/access_tokens" | jq -r .token
  elif [ -n "${ACCESS_TOKEN:-}" ]; then
    printf '%s' "$ACCESS_TOKEN"
  else
    return 1
  fi
}

# 1. Runner files live on the shared /runner volume so the dind sidecar sees the same paths.
sudo chown runner:runner /runner /opt/hostedtoolcache /home/runner
if ! cmp -s /opt/runner-dist/.dist-version /runner/.dist-version 2>/dev/null; then
  log "installing runner files from the image"
  sudo find /runner -mindepth 1 -delete
  cp -a /opt/runner-dist/. /runner/
fi
cd /runner

# 2. Wipe everything the previous job left behind. Dependency caches are the only thing kept.
rm -f .runner .credentials .credentials_rsaparams
sudo rm -rf /runner/_work
mkdir -p /runner/_work
find /runner/_diag -type f -mtime +7 -delete 2>/dev/null || true
sudo find /tmp -mindepth 1 -delete 2>/dev/null || true
sudo find /home/runner -mindepth 1 -maxdepth 1 \
  ! -name .m2 ! -name .gradle ! -name .npm ! -name .cache -exec rm -rf {} +
[ -d /home/runner/.m2 ] && sudo find /home/runner/.m2 -mindepth 1 -maxdepth 1 ! -name repository -exec rm -rf {} +
[ -d /home/runner/.gradle ] && sudo find /home/runner/.gradle -mindepth 1 -maxdepth 1 ! -name caches -exec rm -rf {} +
sudo chown -R runner:runner /home/runner

# 3. Reset the sidecar Docker daemon: no leftover containers, networks or volumes. Images stay cached.
# Skipped on a lite runner, which has no Docker daemon.
if [ "$DOCKER_ENABLED" = "true" ]; then
  for _ in $(seq 1 60); do docker info >/dev/null 2>&1 && break; sleep 2; done
  docker info >/dev/null 2>&1 || fail "the dind sidecar is not reachable"
  ids="$(docker ps -aq)"
  if [ -n "$ids" ]; then
    # shellcheck disable=SC2086
    docker rm -fv $ids >/dev/null
  fi
  docker network prune -f >/dev/null
  docker volume prune -af >/dev/null

  # 4. Free disk only when the host is filling up. /runner is a host volume, so df reports the host disk.
  used="$(df --output=pcent /runner | tail -1 | tr -dc '0-9')"
  if [ "${used:-0}" -ge "$PRUNE_AT_PERCENT" ]; then
    log "host disk at ${used}%, pruning Docker images and build cache"
    docker system prune -af >/dev/null
    docker builder prune -af >/dev/null
  fi
fi

# 5. Register.
token="$(api_token)" || fail "set GITHUB_APP_ID + GITHUB_APP_PRIVATE_KEY_B64, or ACCESS_TOKEN"
reg="$(curl -fsS -X POST -H "Authorization: Bearer ${token}" -H "Accept: application/vnd.github+json" \
  "${API}/${SCOPE_PATH}/actions/runners/registration-token" | jq -r .token)" || fail "could not get a registration token"
[ -n "$reg" ] && [ "$reg" != "null" ] || fail "GitHub returned no registration token"

args=(--unattended --url "$SCOPE_URL" --token "$reg"
  --name "$RUNNER_NAME" --labels "$RUNNER_LABELS"
  --work _work --ephemeral --replace)
# Runner groups exist only in orgs.
[ -n "$GITHUB_REPO" ] || args+=(--runnergroup "$RUNNER_GROUP")
# Without self-hosted, Linux and the CPU type, only jobs that ask for RUNNER_LABELS land here.
[ "${NO_DEFAULT_LABELS:-false}" = "true" ] && args+=(--no-default-labels)
[ "${DISABLE_AUTO_UPDATE:-false}" = "true" ] && args+=(--disableupdate)
./config.sh "${args[@]}" || fail "runner registration failed"

# Chromium baked in with PLAYWRIGHT_VERSION. Without it, Playwright keeps using the cached ~/.cache/ms-playwright.
[ -d /opt/ms-playwright ] && export PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
# The SDK baked in with INSTALL_ANDROID. Gradle finds it through ANDROID_HOME.
[ -d /opt/android-sdk ] && export ANDROID_HOME=/opt/android-sdk ANDROID_SDK_ROOT=/opt/android-sdk

# On a small server, Gradle's memory: this file wins over the project's own gradle.properties.
if [ -n "${GRADLE_JVMARGS:-}" ]; then
  mkdir -p /home/runner/.gradle
  printf 'org.gradle.jvmargs=%s\n' "$GRADLE_JVMARGS" > /home/runner/.gradle/gradle.properties
fi

# 6. Drop every credential before any job code runs. exec keeps them out of /proc/1/environ too.
unset token reg ACCESS_TOKEN GITHUB_APP_ID GITHUB_APP_PRIVATE_KEY_B64 GITHUB_APP_INSTALLATION_ID
log "runner ${RUNNER_NAME} registered, waiting for one job"
exec ./run.sh
