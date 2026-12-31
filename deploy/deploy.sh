#!/usr/bin/env bash
# deploy.sh - test and build locally, ship the release to the server, install/upgrade, restart.
# Same flow as the other self-hosted services (Stezhka):
#
#   cp deploy/deploy.env.sample deploy/deploy.env    # once; fill in your values (gitignored)
#   ./deploy/deploy.sh                                # tests -> build -> sync -> sudo install.sh
#   ./deploy/deploy.sh --skip-tests
#   ./deploy/deploy.sh --local                        # on the server itself, from a git clone:
#                                                     # no SSH, no deploy.env
#
# What is installed is a wheel plus requirements pinned with hashes from uv.lock, wherever it
# was built. You are asked for the SSH key passphrase once and for sudo once.
set -euo pipefail

SKIP_TESTS=0
LOCAL=0
for arg in "$@"; do
    case "$arg" in
        --skip-tests) SKIP_TESTS=1 ;;
        --local) LOCAL=1 ;;
        -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
        *) echo "unknown option: $arg"; exit 1 ;;
    esac
done

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"
ENV_FILE="$HERE/deploy.env"

if [ "$LOCAL" -eq 0 ]; then
    if [ ! -f "$ENV_FILE" ]; then
        echo "ERROR: $ENV_FILE not found. Copy deploy/deploy.env.sample to deploy/deploy.env and fill it in."
        exit 1
    fi
    while IFS='=' read -r key val; do
        [[ "$key" =~ ^[[:space:]]*# ]] && continue
        [[ -z "${key// }" ]] && continue
        val="${val%%#*}"
        key="${key//[[:space:]]/}"
        val="${val#"${val%%[![:space:]]*}"}"
        val="${val%"${val##*[![:space:]]}"}"
        val="${val/\$\{HOME\}/$HOME}"
        [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && export "$key=$val"
    done < "$ENV_FILE"

    : "${REMOTE_USER:?set REMOTE_USER in deploy.env}"
    : "${REMOTE_HOST:?set REMOTE_HOST in deploy.env}"
    REMOTE_PORT="${REMOTE_PORT:-22}"
    SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519}"
    REMOTE_SRC="${REMOTE_SRC:-kalyta-src}"           # relative to the remote user's home
fi

cd "$ROOT"
if [ -n "$(git status --porcelain --untracked-files=no 2>/dev/null)" ]; then
    echo "WARNING: uncommitted changes are being deployed"
fi

if [ "$SKIP_TESTS" -eq 0 ]; then
    echo "== tests"
    uv run --frozen pytest -q || { echo "tests failed - not deploying"; exit 1; }
fi

echo "== build"
RELEASE="$(mktemp -d)"
trap 'rm -rf "$RELEASE"' EXIT
uv build --quiet --wheel --out-dir "$RELEASE/dist"
uv export --quiet --frozen --no-dev --extra ocr --no-emit-project --format requirements-txt \
    --output-file "$RELEASE/requirements.lock"
cp -r deploy "$RELEASE/deploy"
rm -f "$RELEASE/deploy/deploy.env"
cp LICENSE README.md CHANGELOG.md "$RELEASE/"

# How far this is from the release its version names: commits since, the last of them, and
# whether there is more than is committed. Empty for the release itself.
build=""
if commit="$(git rev-parse --short HEAD 2>/dev/null)"; then
    version="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' src/kalyta/__init__.py)"
    since="$(git rev-list --count "v$version..HEAD" 2>/dev/null)" || since=""
    [ "$since" = 0 ] || build="${since:+$since.}g$commit"
    if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
        build="${build:-g$commit}.changed"
    fi
fi
echo "$build" > "$RELEASE/BUILD"

if [ "$LOCAL" -eq 1 ]; then
    echo "== install (sudo)"
    sudo bash "$RELEASE/deploy/install.sh"
    echo "deploy complete"
    exit 0
fi

SSH_OPTS=(-p "$REMOTE_PORT" -i "$SSH_KEY"
          -o ControlMaster=auto -o "ControlPath=/tmp/ssh_mux_kalyta_%r@%h:%p" -o ControlPersist=120)
echo "== connecting to $REMOTE_HOST"
ssh "${SSH_OPTS[@]}" -N -f "$REMOTE_USER@$REMOTE_HOST"

echo "== sync -> ~/$REMOTE_SRC"
rsync -az --delete -e "ssh ${SSH_OPTS[*]}" "$RELEASE/" "$REMOTE_USER@$REMOTE_HOST:$REMOTE_SRC/"

echo "== install on server (sudo)"
ssh -t "${SSH_OPTS[@]}" "$REMOTE_USER@$REMOTE_HOST" "sudo bash $REMOTE_SRC/deploy/install.sh"

ssh "${SSH_OPTS[@]}" -O exit "$REMOTE_USER@$REMOTE_HOST" 2>/dev/null || true
echo "deploy complete"
