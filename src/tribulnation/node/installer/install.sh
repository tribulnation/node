#!/usr/bin/env bash
# Install (or update) a Tribulnation node on Ubuntu 24.04.
#
#   tn node install [--engine-version X.Y.Z] [--origin https://...]... [--no-tailscale]
#                   [--tailscale-authkey-file PATH] [--hostname NAME] [--tailscale-userspace]
#                   [--owner-login LOGIN] [--node-source DIR]
#
# Safe to run again: it keeps your engine config and data, restarts the engine only when
# its version changes, and always restarts tn-node. Unattended login: see docs/install.md, "Automation".
set -euo pipefail

# This script ships inside the tribulnation-node package; `tn node install` runs it as root.
# It installs tn-node $NODE_VERSION from PyPI into /opt/tn/node (keep NODE_VERSION equal to the
# package version), or, with --node-source DIR, from a checkout (for contributors).
NODE_VERSION="0.2.1"
ENGINE_VERSION="0.14.1"
PYTHON_VERSION="3.12.15"
# Exchange connectors installed next to the engine, pinned like the engine itself. The
# engine package brings Hyperliquid and dYdX; the node also manages Aster, Lighter and
# EVEDEX accounts (tribulnation-sdk extras aster, lighter, evedex). Resolved against
# tribulnation-engine 0.14.1; change them together with ENGINE_VERSION. The engine is
# installed with its [strategies] extra (tribulnation-strategies).
CONNECTORS=(
  "tribulnation-sdk[aster,lighter,evedex,hyperliquid,dydx]==4.6.1"
  "tribulnation-hyperliquid==0.23.0"
  "tribulnation-dydx==0.23.0"
  "tribulnation-aster==0.17.1"
  "tribulnation-lighter==0.16.0"
  "tribulnation-evedex==0.2.0"
)
UV_VERSION="0.13.15"
UV_SHA256_x86_64="0bfe1e1319fcf977189b2cae1e39de6525f9412714a580b5c6d209d03e7dceab"
UV_SHA256_aarch64="9c7ffc5ef480251577f6388ef1c09b5d717a61df5b23bdbd03ebf63ee9102767"
DEFAULT_ORIGINS=("https://app.tribulnation.com")

NODE_PORT=8795
# tailscale serve's target: only root and tn-node can connect (tn-node.service makes its
# folder). tn-node believes Tailscale-User-Login only on this socket, never on NODE_PORT.
NODE_SOCKET=/run/tn-node/door.sock
# The engine's port is below 1024: only root can bind it, so no local user can take it
# while the engine restarts and answer tn-node in its place. tn-engine.service gives the
# engine CAP_NET_BIND_SERVICE for it. Nodes installed by 0.2.0 or earlier used 3121
# (OLD_ENGINE_PORT); a rerun moves their engine.toml.
ENGINE_PORT=312
OLD_ENGINE_PORT=3121
OPT=/opt/tn
ENGINE_HOME=/var/lib/tn-engine
NODE_ETC=/etc/tn-node
ENGINE_ETC=/etc/tn-engine
INSTALLER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NODE_SOURCE=""
# For testing only: a package index to take tribulnation-node from instead of PyPI (a local
# index holding a wheel that is not released yet). Unset, PyPI is used.
NODE_INDEX_URL="${TN_NODE_INDEX_URL:-}"

ORIG_ARGS="$*"
WITH_TAILSCALE=1
ORIGINS=()
TS_KEY_FILE=""
TS_HOSTNAME=""
TS_USERSPACE=0
OWNER_LOGIN=""

usage() {
  sed -n '2,9p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-tailscale) WITH_TAILSCALE=0 ;;
    --engine-version) ENGINE_VERSION="${2:?--engine-version needs a value}"; shift ;;
    --origin) ORIGINS+=("${2:?--origin needs a value}"); shift ;;
    --tailscale-authkey-file) TS_KEY_FILE="${2:?--tailscale-authkey-file needs a path}"; shift ;;
    --hostname) TS_HOSTNAME="${2:?--hostname needs a value}"; shift ;;
    --tailscale-userspace) TS_USERSPACE=1 ;;
    --owner-login) OWNER_LOGIN="${2:?--owner-login needs a value}"; shift ;;
    --node-source) NODE_SOURCE="${2:?--node-source needs a directory}"; shift ;;
    -h|--help) usage 0 ;;
    *) echo "Unknown option: $1" >&2; usage 1 ;;
  esac
  shift
done

# shellcheck source=src/tribulnation/node/installer/lib/progress.sh
. "$INSTALLER_DIR/lib/progress.sh"
unset NFT   # the firewall is checked and loaded with /usr/sbin/nft, as tn-firewall.service does
# shellcheck source=src/tribulnation/node/installer/lib/firewall.sh
. "$INSTALLER_DIR/lib/firewall.sh"

die() { say_err "Error: $*"; exit 1; }
redact() { sed -E 's/tskey-[A-Za-z0-9_-]+/tskey-[redacted]/g'; }

[[ "$ENGINE_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+([a-z0-9.]*)?$ ]] || die "bad engine version: $ENGINE_VERSION"
for o in "${ORIGINS[@]}"; do
  [[ "$o" =~ ^https?://[A-Za-z0-9.-]+(:[0-9]+)?$ ]] || die "bad origin (scheme://host[:port], no path): $o"
done
if [[ -n "$TS_HOSTNAME" ]]; then
  [[ "$TS_HOSTNAME" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] || \
    die "bad --hostname (lowercase letters, digits and inner hyphens, at most 63): $TS_HOSTNAME"
fi
if [[ -n "$OWNER_LOGIN" ]]; then
  [[ "$OWNER_LOGIN" =~ ^[A-Za-z0-9._%+@-]{1,254}$ ]] || \
    die "bad --owner-login (a Tailscale login such as you@example.com or you@github): $OWNER_LOGIN"
fi
if [[ -n "$NODE_SOURCE" ]]; then
  [[ -f "$NODE_SOURCE/pyproject.toml" ]] || die "--node-source: no pyproject.toml in $NODE_SOURCE"
  NODE_SOURCE="$(cd "$NODE_SOURCE" && pwd)"
fi
if [[ -n "$NODE_INDEX_URL" ]]; then
  [[ "$NODE_INDEX_URL" =~ ^(https|file)://[^[:space:]]+$ ]] || die "bad TN_NODE_INDEX_URL: $NODE_INDEX_URL"
fi
if [[ $WITH_TAILSCALE -eq 0 && ( -n "$TS_KEY_FILE" || -n "$TS_HOSTNAME" || $TS_USERSPACE -eq 1 ) ]]; then
  die "--no-tailscale cannot be combined with --tailscale-authkey-file, --hostname or --tailscale-userspace"
fi

# Tailscale auth key: from --tailscale-authkey-file, else from TS_AUTHKEY. It is never printed
# and never put on a command line: `tailscale up` reads it from a file (--auth-key=file:PATH).
if [[ -n "$TS_KEY_FILE" ]]; then
  [[ -f "$TS_KEY_FILE" && -r "$TS_KEY_FILE" ]] || die "auth key file not found or not readable: $TS_KEY_FILE"
  mode="$(stat -c %a "$TS_KEY_FILE")"
  (( (8#$mode & 8#077) == 0 )) || \
    die "auth key file $TS_KEY_FILE can be read by others (mode $mode); run: chmod 600 $TS_KEY_FILE"
  ts_key=""
  IFS= read -r ts_key <"$TS_KEY_FILE" || true
  [[ "$ts_key" == tskey-* ]] || die "auth key file $TS_KEY_FILE does not hold a Tailscale auth key (tskey-...)"
  unset ts_key TS_AUTHKEY
elif [[ $WITH_TAILSCALE -eq 0 ]]; then
  unset TS_AUTHKEY
elif [[ -n "${TS_AUTHKEY:-}" ]]; then
  [[ "$TS_AUTHKEY" == tskey-* ]] || die "TS_AUTHKEY does not hold a Tailscale auth key (tskey-...)"
fi


[[ $EUID -eq 0 ]] || die "run as root (tn node install runs it with sudo)"

TS_KEY_TMP=""
CLEANUP=()
cleanup_key() { [[ -z "$TS_KEY_TMP" ]] || rm -f "$TS_KEY_TMP"; }
on_exit() {
  local rc=$? p
  set +e
  cleanup_key
  for p in "${CLEANUP[@]}"; do rm -rf "$p"; done
  if [[ $rc -ne 0 && $PROGRESS_READY -eq 1 ]]; then
    clear_live
    {
      printf '\nThe install stopped%s (exit %d).\n' \
        "${STEP_NAME:+ at step [$STEP_NUM/$STEP_TOTAL] $STEP_NAME}" "$rc"
      printf 'Last 20 lines of %s:\n' "$TN_LOG"
      tail -n 20 "$TN_LOG" | tr '\r' '\n' | tail -n 20 | redact | sed 's/^/  | /'
      printf 'Full log: %s\n' "$TN_LOG"
    } >&4
  fi
}
trap on_exit EXIT
trap 'exit 130' INT TERM
if [[ -z "$TS_KEY_FILE" && -n "${TS_AUTHKEY:-}" ]]; then
  TS_KEY_TMP="$(mktemp /run/tn-ts-authkey.XXXXXX)"   # mktemp creates it 0600
  printf '%s\n' "$TS_AUTHKEY" >"$TS_KEY_TMP"
  TS_KEY_FILE="$TS_KEY_TMP"
fi
unset TS_AUTHKEY

# shellcheck source=/dev/null
. /etc/os-release

steps=13
[[ $WITH_TAILSCALE -eq 0 ]] || steps=16
progress_init "$steps"
printf 'options: %s\n' "$ORIG_ARGS"   # log only; the auth key is never an argument
say "Installing a Tribulnation node (engine $ENGINE_VERSION) in $steps steps."
say "Full log: $TN_LOG"
if [[ "${ID:-}" != "ubuntu" || "${VERSION_ID:-}" != "24.04" ]]; then
  say "Warning: tested on Ubuntu 24.04 only; this is ${PRETTY_NAME:-unknown}."
fi

export UV_PYTHON_INSTALL_DIR="$OPT/python"
export UV_PYTHON_PREFERENCE=only-managed
export UV_CACHE_DIR=/var/cache/tn-install
export UV_NO_PROGRESS=1
UV="$OPT/bin/uv"

missing() {  # missing PKG...: true if any of the Debian packages is not installed
  local p
  for p in "$@"; do
    dpkg-query -W -f='${Status}\n' "$p" 2>/dev/null | grep -q '^install ok installed$' || return 0
  done
  return 1
}

engine_toml_port() {  # engine_toml_port FILE: the port under [daemon], empty if none
  awk '
    /^[[:space:]]*\[/ { sect = $0; sub(/#.*/, "", sect); gsub(/[[:space:]]/, "", sect); next }
    sect == "[daemon]" && /^[[:space:]]*port[[:space:]]*=/ {
      v = $0; sub(/^[^=]*=[[:space:]]*/, "", v); sub(/[[:space:]]*(#.*)?$/, "", v); print v; exit
    }
  ' "$1"
}

engine_toml_set_port() {  # engine_toml_set_port FILE OLD NEW: [daemon] port OLD -> NEW, in one rename
  local f="$1" tmp
  tmp="$(mktemp "$f.XXXXXX")" || return 1
  if ! awk -v old="$2" -v new="$3" '
      /^[[:space:]]*\[/ { sect = $0; sub(/#.*/, "", sect); gsub(/[[:space:]]/, "", sect) }
      sect == "[daemon]" && !done && $0 ~ ("^[[:space:]]*port[[:space:]]*=[[:space:]]*" old "[[:space:]]*(#.*)?$") {
        print "port = " new; done = 1; next
      }
      { print }
    ' "$f" >"$tmp" ||
     ! chown --reference="$f" "$tmp" ||
     ! chmod --reference="$f" "$tmp" ||
     ! mv -f "$tmp" "$f"; then
    rm -f "$tmp"
    return 1
  fi
}

# --- packages and users ----------------------------------------------------------------

step "Installing base packages (curl, ca-certificates, nftables)"
if missing curl ca-certificates nftables; then
  command -v apt-get >/dev/null ||
    die "no apt-get here (the installer needs Debian or Ubuntu): install curl, ca-certificates and nftables (the engine firewall needs it), then run tn node install again"
  apt_get update || die "apt-get update failed (network? see the log)"
  apt_get install -y curl ca-certificates nftables || die "apt-get install curl ca-certificates nftables failed"
else
  say "      already installed"
fi

step "Creating system users tn-engine and tn-node"
for user in tn-engine tn-node; do
  if ! id "$user" >/dev/null 2>&1; then
    home=/nonexistent
    [[ "$user" == tn-engine ]] && home="$ENGINE_HOME"
    useradd --system --user-group --home-dir "$home" --no-create-home \
      --shell /usr/sbin/nologin "$user"
  fi
done

# --- uv and Python (pinned, checksum verified) -----------------------------------------

step "Installing uv $UV_VERSION"
install -d -m 755 "$OPT" "$OPT/bin"
if [[ "$("$UV" --version 2>/dev/null || true)" != "uv $UV_VERSION"* ]]; then
  arch="$(uname -m)"
  case "$arch" in
    x86_64) sha="$UV_SHA256_x86_64" ;;
    aarch64) sha="$UV_SHA256_aarch64" ;;
    *) die "unsupported CPU: $arch" ;;
  esac
  tmp="$(mktemp -d)"
  CLEANUP+=("$tmp")
  tarball="uv-$arch-unknown-linux-gnu.tar.gz"
  run "downloading uv from github.com…" curl -fsSL -o "$tmp/$tarball" \
    "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$tarball" || \
    die "could not download uv from github.com (network?)"
  echo "$sha  $tmp/$tarball" | sha256sum --check --quiet || die "the uv download does not match its checksum"
  tar -xzf "$tmp/$tarball" -C "$tmp" --strip-components=1
  install -m 755 "$tmp/uv" "$UV"
else
  say "      already installed"
fi

step "Installing Python $PYTHON_VERSION"
run "downloading and installing Python $PYTHON_VERSION…" "$UV" python install "$PYTHON_VERSION" || \
  die "could not install Python $PYTHON_VERSION (network? see the log)"

# --- engine and tn-node ----------------------------------------------------------------

step "Installing the engine (tribulnation-engine $ENGINE_VERSION)"
# One folder per engine version and connector set: a changed pin installs next to the
# running engine and switches over, so a failed install leaves the running one alone.
engine_reqs=("tribulnation-engine[strategies]==$ENGINE_VERSION" "${CONNECTORS[@]}")
reqs_id="$(printf '%s\n' "${engine_reqs[@]}" | sha256sum | cut -c1-8)"
engine_venv="$OPT/engine-$ENGINE_VERSION-$reqs_id"
install_engine() {
  "$UV" venv --python "$PYTHON_VERSION" "$engine_venv" &&
    "$UV" pip install --python "$engine_venv/bin/python" "${engine_reqs[@]}"
}
engine_complete() {  # every pinned package at its version, every connector importable
  "$engine_venv/bin/python" -I -c '
import importlib.metadata as m, importlib.util as u, re, sys
for req in sys.argv[1:]:
  name, version = re.sub(r"\[.*\]", "", req).split("==")
  if m.version(name) != version:
    sys.exit(1)
for family in ("hyperliquid", "dydx", "aster", "lighter", "evedex"):
  if u.find_spec("tribulnation." + family) is None:
    sys.exit(1)
' "${engine_reqs[@]}" 2>/dev/null
}
if [[ ! -x "$engine_venv/bin/python" ]] || ! engine_complete; then
  rm -rf "$engine_venv"
  if ! run "downloading and installing tribulnation-engine $ENGINE_VERSION and its connectors…" \
      install_engine || ! engine_complete; then
    rm -rf "$engine_venv"
    die "could not install tribulnation-engine $ENGINE_VERSION; the running engine (if any) is unchanged"
  fi
else
  say "      already installed"
fi

if [[ -n "$NODE_SOURCE" ]]; then
  node_label="tn-node from $NODE_SOURCE"
  node_args=(--reinstall-package tribulnation-node "$NODE_SOURCE")
else
  node_label="tribulnation-node $NODE_VERSION"
  node_args=("tribulnation-node==$NODE_VERSION")
  [[ -z "$NODE_INDEX_URL" ]] || node_args=(--index "$NODE_INDEX_URL" "${node_args[@]}")
fi
step "Installing tn-node ($node_label)"
install_node() {
  { [[ -x "$OPT/node/bin/python" ]] || "$UV" venv --python "$PYTHON_VERSION" "$OPT/node"; } &&
    "$UV" pip install --python "$OPT/node/bin/python" "${node_args[@]}"
}
run "installing $node_label…" install_node || die "could not install $node_label (see the log)"
ln -sfn "$OPT/node/bin/tn" /usr/local/bin/tn
chmod -R go-w "$OPT"

# --- configuration ---------------------------------------------------------------------

step "Writing configuration"
install -d -o tn-engine -g tn-engine -m 700 "$ENGINE_HOME"
if [[ ! -f "$ENGINE_HOME/engine.toml" ]]; then
  install -o tn-engine -g tn-engine -m 600 /dev/null "$ENGINE_HOME/engine.toml"
  cat >"$ENGINE_HOME/engine.toml" <<EOF
# Tribulnation engine config. install.sh writes it once and never overwrites it.
# Keep secrets in /etc/tn-engine/credentials.env and refer to them as "\$NAME".
# The daemon must stay on 127.0.0.1: tn-node is the only way in.

[daemon]
host = "127.0.0.1"
port = $ENGINE_PORT
socket = "/run/tn-engine/gateway.sock"
db = "$ENGINE_HOME/engine.db"
EOF
fi
# An engine.toml from 0.2.0 or earlier has the engine on $OLD_ENGINE_PORT, which any local
# user could take while the engine restarts: move it to $ENGINE_PORT (the [daemon] port only).
ENGINE_PORT_MOVED=0
if [[ "$(engine_toml_port "$ENGINE_HOME/engine.toml")" == "$OLD_ENGINE_PORT" ]]; then
  engine_toml_set_port "$ENGINE_HOME/engine.toml" "$OLD_ENGINE_PORT" "$ENGINE_PORT" ||
    die "could not move the engine to port $ENGINE_PORT in $ENGINE_HOME/engine.toml (see the log)"
  ENGINE_PORT_MOVED=1
  say "      moved the engine from port $OLD_ENGINE_PORT to $ENGINE_PORT (engine.toml)"
fi
port_now="$(engine_toml_port "$ENGINE_HOME/engine.toml")"
[[ "$port_now" == "$ENGINE_PORT" ]] ||
  die "$ENGINE_HOME/engine.toml has the engine on port ${port_now:-?} under [daemon]; tn-node and its firewall expect $ENGINE_PORT: set \"port = $ENGINE_PORT\" there and run tn node install again"
unpriv="$(cat /proc/sys/net/ipv4/ip_unprivileged_port_start 2>/dev/null || echo 1024)"
[[ "$unpriv" =~ ^[0-9]+$ && "$unpriv" -gt "$ENGINE_PORT" ]] ||
  say "      Warning: net.ipv4.ip_unprivileged_port_start is $unpriv here, so any user can bind port $ENGINE_PORT while the engine restarts; set it back to 1024"
chown tn-engine:tn-engine "$ENGINE_HOME/engine.toml"
chmod 600 "$ENGINE_HOME/engine.toml"
# The engine's secrets: loaded by tn-engine.service (EnvironmentFile=), written by tn-ctl.
# Root owns them; the engine can only read them. An older node's .env is moved here below.
install -d -o root -g tn-engine -m 750 "$ENGINE_ETC"
if [[ ! -f "$ENGINE_ETC/credentials.env" ]]; then
  install -o root -g tn-engine -m 640 /dev/null "$ENGINE_ETC/credentials.env"
  echo "# Secrets for engine.toml, one NAME='value' per line (root:tn-engine, 0640)." \
    >"$ENGINE_ETC/credentials.env"
fi
chown root:tn-engine "$ENGINE_ETC/credentials.env"
chmod 640 "$ENGINE_ETC/credentials.env"

install -d -m 755 "$NODE_ETC"
if [[ ${#ORIGINS[@]} -eq 0 ]]; then
  if [[ -f "$NODE_ETC/node.toml" ]] && grep -q '^allowed_origins' "$NODE_ETC/node.toml"; then
    origins_line="$(grep '^allowed_origins' "$NODE_ETC/node.toml")"   # keep earlier --origin
  else
    ORIGINS=("${DEFAULT_ORIGINS[@]}")
  fi
fi
if [[ ${#ORIGINS[@]} -gt 0 ]]; then
  origins_line="allowed_origins = [$(printf '"%s", ' "${ORIGINS[@]}" | sed 's/, $//')]"
fi
# The owner's Tailscale login: --owner-login, else the one from the last run, else (below,
# once the machine is logged in) the user who logged it in.
owner_line=""
if [[ -n "$OWNER_LOGIN" ]]; then
  owner_line="owner_login = \"$OWNER_LOGIN\""
elif [[ -f "$NODE_ETC/node.toml" ]]; then
  owner_line="$(grep -E '^owner_login = "[A-Za-z0-9._%+@-]{1,254}"$' "$NODE_ETC/node.toml" || true)"
fi
# The tailnet name from the last run stays until this run's `tailscale serve` rewrites it.
dns_line=""
if [[ $WITH_TAILSCALE -eq 1 && -f "$NODE_ETC/node.toml" ]]; then
  dns_line="$(grep -E '^tailscale_dns_name = "[a-z0-9.-]+"$' "$NODE_ETC/node.toml" || true)"
fi
write_node_toml() {
  cat >"$NODE_ETC/node.toml" <<EOF
# tn-node config. install.sh rewrites it on every run (pass --origin to change origins).
host = "127.0.0.1"
port = $NODE_PORT
door_socket = "$NODE_SOCKET"
engine_url = "http://127.0.0.1:$ENGINE_PORT"
engine_version = "$ENGINE_VERSION"
$origins_line
$owner_line
$dns_line
EOF
  chown root:root "$NODE_ETC/node.toml"
  chmod 644 "$NODE_ETC/node.toml"   # no secrets in it; `tn node status` reads it without sudo
}
write_node_toml

step "Installing the engine firewall (only tn-node reaches port $ENGINE_PORT)"
# tn-engine has no login on 127.0.0.1:$ENGINE_PORT: without this any local program could
# skip tn-node's scopes and deny rules. Its own nftables table (lib/firewall.sh), loaded by
# tn-firewall.service, which tn-engine requires. Written here, loaded before the engine starts.
fw_need_nft() {  # nft at $NFT, else nftables from apt, else stop: no engine without it
  [[ -x "$NFT" ]] && return 0
  command -v apt-get >/dev/null ||
    die "$NFT not found and no apt-get here: install nftables (the engine firewall needs it), then run tn node install again"
  { apt_get update && apt_get install -y nftables && [[ -x "$NFT" ]]; } ||
    die "could not install nftables (see the log); tn-engine does not start without its firewall"
}
fw_need_nft
tn_fw_write "$TN_FW_FILE" "$(id -u tn-node)" "$(id -g tn-node)" "$ENGINE_PORT" ||
  die "could not write the engine firewall $TN_FW_FILE (nft refused it? see the log)"
say "      wrote $TN_FW_FILE (table $TN_FW_TABLE)"

# --- systemd ---------------------------------------------------------------------------

step "Installing systemd units (tn-firewall, tn-engine, tn-node, tn-ctl)"
for unit in tn-firewall.service tn-engine.service tn-node.service tn-ctl.service tn-ctl.path; do
  install -m 644 "$INSTALLER_DIR/systemd/$unit" "/etc/systemd/system/$unit"
done
run "reloading systemd…" systemctl daemon-reload || die "systemctl daemon-reload failed (see the log)"

step "Moving engine secrets to $ENGINE_ETC/credentials.env"
# Older nodes kept them in $ENGINE_HOME/.env; tn-ctl moves them (same lock as its requests)
# and leaves .env empty, so a deleted key cannot linger there. Before the engine restarts.
run "moving secrets…" "$OPT/node/bin/tn-node" ctl --migrate --config "$NODE_ETC/node.toml" ||
  die "could not move the engine's .env into $ENGINE_ETC/credentials.env (see the log)"

step "Enabling the tn-ctl helper (account changes and engine restarts)"
# Only after the units are installed and systemd has reloaded them. The path unit watches
# tn-node's request folder; tn-ctl.service itself runs only when a request is queued.
run "enabling tn-ctl.path…" systemctl enable -q --now tn-ctl.path ||
  die "could not enable tn-ctl.path (see: journalctl -u tn-ctl.path)"

step "Starting tn-engine and tn-node (systemd)"
# The firewall first. A reload when it already runs: the new file replaces the table without
# restarting the engine (a restart of tn-firewall would restart it, tn-engine requires it).
systemctl enable -q tn-firewall || die "could not enable tn-firewall (see the log)"
run "loading the engine firewall…" systemctl reload-or-restart tn-firewall ||
  die "could not load the engine firewall (see: journalctl -u tn-firewall -n 50); tn-engine does not start without it"
tn_fw_loaded "$ENGINE_PORT" ||
  die "the engine firewall (table $TN_FW_TABLE) is not loaded (see: sudo nft list table $TN_FW_TABLE)"
say "      engine firewall loaded: only user or group tn-node reach 127.0.0.1:$ENGINE_PORT"
previous="$(readlink "$OPT/engine" 2>/dev/null || true)"
ln -sfn "$engine_venv" "$OPT/engine"
systemctl enable -q tn-engine tn-node
systemctl reset-failed tn-engine tn-node 2>/dev/null || true   # clear an old start-limit hit
if [[ "$previous" != "$engine_venv" || $ENGINE_PORT_MOVED -eq 1 ]]; then
  run "restarting tn-engine…" systemctl restart tn-engine
else
  run "starting tn-engine…" systemctl start tn-engine
fi
run "restarting tn-node…" systemctl restart tn-node
for old in "$OPT"/engine-*; do
  [[ "$old" == "$engine_venv" ]] || rm -rf "$old"
done

step "Waiting for the engine to answer"
engine_healthy() {
  curl -fsS --max-time 3 "http://127.0.0.1:$NODE_PORT/status" 2>/dev/null | grep -q '"healthy":true'
}
if wait_until "waiting for the engine to answer…" 120 engine_healthy; then
  say "      tn-engine and tn-node are running."
else
  journalctl -u tn-engine -n 15 --no-pager 2>&1 || true   # into the log, shown below
  say_err "The engine did not report healthy within 2 minutes. Check:"
  say_err "  journalctl -u tn-engine -n 50"
  say_err "  journalctl -u tn-node -n 50"
  exit 1
fi

# --- tailscale -------------------------------------------------------------------------

ts_serve_proxies() {  # print every proxy target in `tailscale serve status --json`, one a line
  tailscale serve status --json 2>/dev/null | "$OPT/node/bin/python" -I -c '
import json, sys
def walk(v):
  if isinstance(v, dict):
    for k, x in v.items():
      if k == "Proxy" and isinstance(x, str):
        print(x)
      walk(x)
  elif isinstance(v, list):
    for x in v:
      walk(x)
try:
  walk(json.load(sys.stdin))
except ValueError:
  pass
'
}
ts_serve_targets_door() {  # 443 goes to the door socket and nothing goes to the old TCP target
  local targets
  targets="$(ts_serve_proxies)"
  grep -qxF "unix:$NODE_SOCKET" <<<"$targets" &&
    ! grep -qE "^http://(127\.0\.0\.1|localhost):$NODE_PORT/?\$" <<<"$targets"
}

# --no-tailscale on a machine an older install published 127.0.0.1:$NODE_PORT from: the owner
# header no longer counts there, so move it to the door socket (nothing else changes).
if [[ $WITH_TAILSCALE -eq 0 ]] && command -v tailscale >/dev/null && test -S "$NODE_SOCKET" &&
   ts_serve_proxies | grep -qE "^http://(127\.0\.0\.1|localhost):$NODE_PORT/?\$"; then
  if run "moving tailscale serve to tn-node's door socket…" \
       tailscale serve --bg --https=443 "unix:$NODE_SOCKET"; then
    say "      tailscale serve moved from http://127.0.0.1:$NODE_PORT to unix:$NODE_SOCKET"
  else
    say "      Warning: could not move tailscale serve to unix:$NODE_SOCKET (see the log)"
  fi
fi

if [[ $WITH_TAILSCALE -eq 0 ]]; then
  step_close
  say ""
  say "Installed in $(fmt_secs "$SECONDS"). Skipped Tailscale (--no-tailscale): tn-node answers on http://127.0.0.1:$NODE_PORT (tokens) and $NODE_SOCKET (root only) only."
  exit 0
fi

ts_field() {  # print one field of `tailscale status --json` (Python from the tn-node venv)
  tailscale status --json 2>/dev/null | "$OPT/node/bin/python" -c "
import json, sys
from tribulnation.node.config import owner_login_from_status
s = json.load(sys.stdin)
print({
  'state': lambda: s.get('BackendState') or '',
  'dns': lambda: ((s.get('Self') or {}).get('DNSName') or '').rstrip('.'),
  'magicdns': lambda: str(bool((s.get('CurrentTailnet') or {}).get('MagicDNSEnabled'))),
  'https': lambda: str(bool(s.get('CertDomains'))),
  'owner': lambda: owner_login_from_status(s) or '',
}['$1']())" 2>/dev/null || true
}

step "Installing Tailscale"
if ! command -v tailscale >/dev/null; then
  codename="${VERSION_CODENAME:-noble}"
  run "adding the Tailscale package repository…" curl -fsSL \
    "https://pkgs.tailscale.com/stable/ubuntu/$codename.noarmor.gpg" \
    -o /usr/share/keyrings/tailscale-archive-keyring.gpg || die "could not reach pkgs.tailscale.com"
  run "adding the Tailscale package repository…" curl -fsSL \
    "https://pkgs.tailscale.com/stable/ubuntu/$codename.tailscale-keyring.list" \
    -o /etc/apt/sources.list.d/tailscale.list || die "could not reach pkgs.tailscale.com"
  apt_get update || die "apt-get update failed (network? see the log)"
  apt_get install -y tailscale || die "apt-get install tailscale failed"
else
  say "      already installed ($(tailscale version 2>/dev/null | head -1))"
fi

# Without /dev/net/tun (most containers) tailscaled runs its own network stack in userspace.
# `tailscale serve` (inbound HTTPS from the tailnet) works the same in that mode.
if [[ $TS_USERSPACE -eq 0 && ! -c /dev/net/tun ]]; then
  say "      No /dev/net/tun here: running tailscaled in userspace networking mode."
  TS_USERSPACE=1
fi
ts_restart=0
if [[ $TS_USERSPACE -eq 1 ]] && ! grep -q -- '--tun=userspace-networking' /etc/default/tailscaled 2>/dev/null; then
  if grep -q '^FLAGS=' /etc/default/tailscaled 2>/dev/null; then
    sed -i 's/^FLAGS="\(.*\)"$/FLAGS="\1 --tun=userspace-networking"/' /etc/default/tailscaled
  else
    echo 'FLAGS="--tun=userspace-networking"' >>/etc/default/tailscaled
  fi
  ts_restart=1
fi
run "starting tailscaled…" systemctl enable --now -q tailscaled
[[ $ts_restart -eq 0 ]] || run "restarting tailscaled…" systemctl restart tailscaled
wait_until "waiting for tailscaled to start…" 30 test -S /var/run/tailscale/tailscaled.sock || \
  die "tailscaled did not start within 30 s. Check: journalctl -u tailscaled -n 50"

# A fresh cloud machine is often called "localhost" (a rebuilt Linode) or "ubuntu": a useless
# tailnet name. Without --hostname, such a machine becomes tn-node, in the tailnet and in the OS.
is_default_hostname() {
  case "${1,,}" in
    ""|"(none)"|localhost|localhost.localdomain|localhost4|localhost6|ubuntu|debian|linux) return 0 ;;
  esac
  return 1
}
os_hostname="$(hostname 2>/dev/null || true)"
if [[ -z "$TS_HOSTNAME" ]] && is_default_hostname "$os_hostname"; then
  TS_HOSTNAME=tn-node
  if timeout 20 hostnamectl set-hostname tn-node 2>/dev/null || { hostname tn-node && echo tn-node >/etc/hostname; } 2>/dev/null; then
    # So that sudo and friends can resolve the new name.
    grep -qE '^[^#]*[[:space:]]tn-node([[:space:]]|$)' /etc/hosts 2>/dev/null || \
      printf '127.0.1.1\ttn-node\n' >>/etc/hosts 2>/dev/null || true
    say "      This machine was called \"${os_hostname:-(empty)}\": renamed it to tn-node (hostnamectl set-hostname tn-node)."
  else
    say "      This machine is called \"${os_hostname:-(empty)}\"; could not rename it, but it joins your tailnet as tn-node."
  fi
fi
ts_up_args=()
[[ -z "$TS_HOSTNAME" ]] || ts_up_args+=(--hostname "$TS_HOSTNAME")
ts_name="${TS_HOSTNAME:-$(printf '%s' "${os_hostname%%.*}" | tr '[:upper:]' '[:lower:]')}"

# tailscale up with the key file; its output (redacted) goes to the log.
ts_up_key() {
  timeout 90 tailscale up --auth-key="file:$TS_KEY_FILE" "${ts_up_args[@]}" 2>&1 | redact
  return "${PIPESTATUS[0]}"
}

# tailscale up with the login link: show the link as soon as tailscale prints it, then tick
# while the user approves the machine in the browser (up to 30 minutes).
ts_up_link() {
  local out pid url="" start=$SECONDS reminded=$SECONDS rc=0 label="starting the Tailscale login…"
  out="$(mktemp)"
  CLEANUP+=("$out")
  tailscale up "${ts_up_args[@]}" >"$out" 2>&1 </dev/null &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    if [[ -z "$url" ]]; then
      url="$(grep -oE 'https://[^[:space:]]+' "$out" | head -1)" || true
      if [[ -n "$url" ]]; then
        say ""
        say "      Open this link in your browser and approve this machine:"
        say ""
        say "        $url"
        say ""
        start=$SECONDS
        reminded=$SECONDS
        label="waiting for you to approve this machine in the browser…"
      fi
    elif ! is_tty && (( SECONDS - reminded >= 60 )); then
      # Without a terminal the ticking lines scroll the link away: repeat it once a minute.
      say "      Still waiting. Open this link and approve this machine: $url"
      reminded=$SECONDS
    fi
    if (( SECONDS - start >= 1800 )); then
      kill "$pid" 2>/dev/null || true
      clear_live
      say_err "The machine was not approved within 30 minutes. Run tn node install again for a new link."
      return 1
    fi
    _tick "$label" "$start"
    sleep 0.25
  done
  wait "$pid" || rc=$?
  clear_live
  redact <"$out"
  return $rc
}

step "Logging this machine in to your tailnet"
if [[ "$(ts_field state)" == "Running" ]]; then
  say "      already logged in"
  [[ -z "$TS_KEY_FILE" ]] || say "      (the auth key is not used)"
  [[ -z "$TS_HOSTNAME" ]] || tailscale set --hostname "$TS_HOSTNAME"
elif [[ -n "$TS_KEY_FILE" ]]; then
  say "      This machine will join your tailnet as $ts_name (Tailscale adds -1 if that name is taken)."
  up_help="$(tailscale up --help 2>&1 || true)"
  [[ "$up_help" == *file:* ]] || \
    die "this tailscale ($(tailscale version | head -1)) cannot read the auth key from a file; update Tailscale"
  rc=0
  run "logging in with the auth key…" ts_up_key || rc=$?
  cleanup_key
  if [[ $rc -ne 0 ]]; then
    [[ $rc -eq 124 ]] && why="no answer in 90 s" || why="exit $rc"
    die "tailscale up with the auth key failed ($why). The key may be wrong, expired, revoked or already used (one-off keys work once); make a new one at https://login.tailscale.com/admin/settings/keys"
  fi
  say "      logged in with the auth key"
else
  say "      This machine will join your tailnet as $ts_name (Tailscale adds -1 if that name is taken)."
  ts_up_link || die "the Tailscale login did not finish (see the log)"
  say "      logged in"
fi

# The owner: the browser requests tn-node treats as yours (see docs/access.md, "Who is the owner").
if [[ -z "$owner_line" ]]; then
  owner="$(ts_field owner)"
  if [[ "$owner" =~ ^[A-Za-z0-9._%+@-]{1,254}$ ]]; then
    owner_line="owner_login = \"$owner\""
  fi
fi
if [[ -n "$owner_line" ]]; then
  say "      Owner (the Tailscale login whose browser may use this node): ${owner_line#owner_login = }"
else
  say "      No owner: this machine is tagged (or Tailscale did not say who logged it in), so only"
  say "      tokens work. To use it from the Terminal, run again with --owner-login you@example.com"
fi

step "Publishing tn-node on your tailnet (HTTPS)"
if [[ "$(ts_field magicdns)" != "True" || "$(ts_field https)" != "True" ]]; then
  say_err ""
  say_err "Your tailnet needs MagicDNS and HTTPS certificates:"
  say_err "  1. Open https://login.tailscale.com/admin/dns"
  say_err "  2. Turn on MagicDNS (if it is off)."
  say_err "  3. Under \"HTTPS Certificates\", click \"Enable HTTPS\"."
  say_err "Then run this script again."
  exit 1
fi
wait_until "waiting for tn-node's door socket…" 30 test -S "$NODE_SOCKET" || \
  die "tn-node did not open $NODE_SOCKET within 30 s. Check: journalctl -u tn-node -n 50"
# The door socket, not 127.0.0.1:$NODE_PORT (any local process can reach that). A rerun
# replaces an older node's http://127.0.0.1:$NODE_PORT target here.
run "tailscale serve…" tailscale serve --bg --https=443 "unix:$NODE_SOCKET" || \
  die "tailscale serve failed (see the log)"
ts_serve_targets_door ||
  die "tailscale serve does not point at unix:$NODE_SOCKET (see: tailscale serve status)"
dns="$(ts_field dns)"
# Ask for the certificate now (it is cached for serve), so the first request is fast. The copy
# written here is deleted right away.
cert_dir="$(mktemp -d /run/tn-cert.XXXXXX)"
CLEANUP+=("$cert_dir")
if run "getting the HTTPS certificate for $dns (can take a minute)…" timeout 120 \
     tailscale cert --cert-file "$cert_dir/cert.pem" --key-file "$cert_dir/key.pem" "$dns"; then
  say "      HTTPS certificate ready"
else
  say "      The HTTPS certificate is not ready yet; the first request may take a minute."
  say "      Check later: sudo tailscale cert $dns (or journalctl -u tailscaled -n 50)"
fi
rm -rf "$cert_dir"
# tn-node asks tailscaled for this name itself; node.toml keeps a copy as a fallback for /status.
[[ -z "$dns" ]] || dns_line="tailscale_dns_name = \"$dns\""
write_node_toml
run "restarting tn-node…" systemctl restart tn-node
if [[ -n "$dns" ]]; then
  status_dns() {
    curl -fsS --max-time 3 "http://127.0.0.1:$NODE_PORT/status" 2>/dev/null | grep -qF "\"dns_name\":\"$dns\""
  }
  if wait_until "checking that tn-node reports $dns…" 30 status_dns; then
    say "      tn-node reports its tailnet name: $dns"
  else
    say "      Warning: tn-node does not report $dns yet. Check: tn node status"
  fi
fi
step_close

say ""
say "Done in $(fmt_secs "$SECONDS"). Your node: https://$dns"
while IFS= read -r line; do say "$line"; done <<EOF

Next steps:
  1. Check it from any device on your tailnet:  curl https://$dns/status
  2. In the Terminal, open /execution and connect this node with the address above.
  3. Optional: turn off key expiry for this machine in the Tailscale admin console
     (Machines > this machine > Disable key expiry), or it drops off after ~180 days.
EOF
