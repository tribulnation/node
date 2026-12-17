#!/usr/bin/env bash
# Install (or update) a Tribulnation node on Ubuntu 24.04, in one line:
#
#   curl -fsSL https://raw.githubusercontent.com/tribulnation/node/main/install.sh | sudo bash
#   curl -fsSL https://raw.githubusercontent.com/tribulnation/node/main/install.sh | sudo bash -s -- --no-tailscale
#
# It downloads a pinned uv (checksum verified) and runs `tn node install` from
# tribulnation-node $NODE_VERSION on PyPI, passing its options on (see docs/install.md). Run
# from a checkout (`sudo ./install.sh`), it installs tn-node from that checkout instead.
#
# Everything is inside main(), called on the last line inside braces: a download cut short
# anywhere runs nothing (a cut inside the braces leaves them unclosed, a syntax error).
set -euo pipefail

main() {
  # Keep these equal to the installer the package ships
  # (src/tribulnation/node/installer/install.sh) and NODE_VERSION to the package version.
  local NODE_VERSION="0.2.1"
  local PYTHON_VERSION="3.12.15"
  local UV_VERSION="0.13.15"
  local UV_SHA256_x86_64="0bfe1e1319fcf977189b2cae1e39de6525f9412714a580b5c6d209d03e7dceab"
  local UV_SHA256_aarch64="9c7ffc5ef480251577f6388ef1c09b5d717a61df5b23bdbd03ebf63ee9102767"
  local OPT=/opt/tn

  # From a checkout: the installer next to this script, with tn-node from the checkout.
  # Piped into bash, BASH_SOURCE[0] is the literal "main" (and $0 is "bash"): no checkout then,
  # even if the current folder holds a file named main.
  local here="" bundled self="${BASH_SOURCE[0]:-}"
  if [[ "$self" == main && "$0" != main ]]; then
    self=""
  fi
  if [[ -n "$self" && -f "$self" ]]; then
    here="$(cd "$(dirname "$self")" && pwd)"
  fi
  bundled="$here/src/tribulnation/node/installer/install.sh"
  if [[ -n "$here" && -f "$bundled" && -f "$here/pyproject.toml" ]]; then
    exec bash "$bundled" --node-source "$here" "$@"
  fi

  # As root, --help goes on to tn node install, which parses the options properly (an option
  # value such as `--hostname -h` is not taken for help). Without root nothing can run, so any
  # -h or --help prints this short help instead of the error.
  if [[ $EUID -ne 0 ]]; then
    local arg
    for arg in "$@"; do
      if [[ "$arg" == -h || "$arg" == --help ]]; then
        echo "Usage: curl -fsSL https://raw.githubusercontent.com/tribulnation/node/main/install.sh | sudo bash -s -- [OPTIONS]"
        echo "Options are those of tn node install: see https://github.com/tribulnation/node/blob/main/docs/install.md"
        return 0
      fi
    done
    echo "Error: run as root (... | sudo bash)" >&2
    return 1
  fi
  # For testing only: a package index holding a tribulnation-node wheel not on PyPI yet.
  local index_args=()
  if [[ -n "${TN_NODE_INDEX_URL:-}" ]]; then
    [[ "$TN_NODE_INDEX_URL" =~ ^(https|file)://[^[:space:]]+$ ]] || {
      echo "Error: bad TN_NODE_INDEX_URL: $TN_NODE_INDEX_URL" >&2
      return 1
    }
    index_args=(--index "$TN_NODE_INDEX_URL")
  fi
  local tool
  for tool in curl tar sha256sum; do
    command -v "$tool" >/dev/null || { echo "Error: $tool is needed" >&2; return 1; }
  done

  # The same uv the installer pins, in the same place, so its own uv step finds it.
  local uv="$OPT/bin/uv"
  install -d -m 755 "$OPT" "$OPT/bin"
  if [[ "$("$uv" --version 2>/dev/null || true)" != "uv $UV_VERSION"* ]]; then
    local arch sha tmp tarball
    arch="$(uname -m)"
    case "$arch" in
      x86_64) sha="$UV_SHA256_x86_64" ;;
      aarch64) sha="$UV_SHA256_aarch64" ;;
      *) echo "Error: unsupported CPU: $arch" >&2; return 1 ;;
    esac
    tmp="$(mktemp -d)"
    tarball="uv-$arch-unknown-linux-gnu.tar.gz"
    echo "Downloading uv $UV_VERSION…"
    if ! curl -fsSL -o "$tmp/$tarball" \
        "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$tarball"; then
      rm -rf "$tmp"
      echo "Error: could not download uv from github.com (network?)" >&2
      return 1
    fi
    if ! echo "$sha  $tmp/$tarball" | sha256sum --check --quiet; then
      rm -rf "$tmp"
      echo "Error: the uv download does not match its checksum" >&2
      return 1
    fi
    tar -xzf "$tmp/$tarball" -C "$tmp" --strip-components=1
    install -m 755 "$tmp/uv" "$uv"
    rm -rf "$tmp"
  fi

  # The Python and cache the installer uses too, so it does not download them again.
  export UV_PYTHON_INSTALL_DIR="$OPT/python"
  export UV_PYTHON_PREFERENCE=only-managed
  export UV_CACHE_DIR=/var/cache/tn-install
  export UV_NO_PROGRESS=1
  echo "Fetching tribulnation-node $NODE_VERSION…"
  # stdin is this script when piped: the installer never reads it.
  exec "$uv" tool run --quiet --python "$PYTHON_VERSION" "${index_args[@]}" \
    --from "tribulnation-node==$NODE_VERSION" tn-node install "$@" </dev/null
}

{ main "$@"; }
