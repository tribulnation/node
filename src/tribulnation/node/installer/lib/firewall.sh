# shellcheck shell=bash
# The engine firewall: tn-engine answers on 127.0.0.1 (port 312) with no login, so
# without this any local program could skip tn-node's scopes and deny rules. The node owns
# one nftables table, "inet tn_node": on this machine only sockets of user tn-node or of
# group tn-node may open TCP to the engine port; everyone else gets a TCP reset (connection
# refused). tn-node runs as tn-node:tn-node; tn-ctl runs as root with Group=tn-node (it
# checks the engine's health there). Plain root (group root) is refused on purpose: a root
# daemon that forwards to localhost would carry anyone straight to the engine. tailscaled in
# userspace-networking mode does exactly that: a tailnet peer's connection to the node's
# 100.x address and some port is dialled on to 127.0.0.1 and that port, as root. An admin
# shell reaches the engine with `sudo -g tn-node ...`.
# tn-firewall.service loads the file at boot, before tn-engine (which requires it). Sourced
# by install.sh and uninstall.sh; tests/test_firewall.py sources it on its own.
#
# Only this table is ever touched: never `flush ruleset`, never another table (ufw, docker,
# tailscale's ts-* chains live elsewhere).

TN_FW_FAMILY=inet
TN_FW_NAME=tn_node
TN_FW_TABLE="$TN_FW_FAMILY $TN_FW_NAME"
# shellcheck disable=SC2034  # used by install.sh and uninstall.sh
TN_FW_FILE=/etc/tn-node/nft/tn-node.nft
# install.sh and uninstall.sh unset NFT before sourcing this, so they check and load with
# the same binary as tn-firewall.service; the tests point it at a fake.
NFT="${NFT:-/usr/sbin/nft}"

# tn_fw_render NODE_UID NODE_GID PORT: print the ruleset. Loading it with `nft -f` replaces
# the table in one transaction ("table" makes sure it exists so "delete" never fails, then it
# is made again), so a rerun never leaves two copies and never a moment without the rule.
#   output: anything leaving through lo (127.0.0.1, ::1, or this machine's own addresses)
#     to the port from a socket whose owner is neither user tn-node nor group tn-node (the
#     socket's fsuid and fsgid, as seen from the first user namespace) -> TCP reset. A packet
#     with no full socket (the kernel's own replies) matches neither test and passes.
#   input: the port from any other interface -> TCP reset, should engine.toml ever be
#     changed to listen beyond loopback.
tn_fw_render() {
  local uid="$1" gid="$2" port="$3"
  [[ "$uid" =~ ^[0-9]+$ && "$uid" -ne 0 ]] || { echo "tn_fw_render: bad tn-node uid: $uid" >&2; return 1; }
  [[ "$gid" =~ ^[0-9]+$ && "$gid" -ne 0 ]] || { echo "tn_fw_render: bad tn-node gid: $gid" >&2; return 1; }
  [[ "$port" =~ ^[0-9]+$ && "$port" -ge 1 && "$port" -le 65535 ]] || { echo "tn_fw_render: bad port: $port" >&2; return 1; }
  cat <<EOF
#!/usr/sbin/nft -f
# Written by tn-node's installer; loaded by tn-firewall.service. Do not edit: a rerun of
# tn node install rewrites it. Only user tn-node (uid $uid) and group tn-node (gid $gid) may
# connect to tn-engine on port $port; any other local program, root included (use
# "sudo -g tn-node"), gets a TCP reset. Touches only table $TN_FW_TABLE.
table $TN_FW_TABLE
delete table $TN_FW_TABLE
table $TN_FW_TABLE {
	chain output {
		type filter hook output priority filter; policy accept;
		oifname "lo" tcp dport $port meta skuid != $uid meta skgid != $gid counter reject with tcp reset comment "tn-engine: only user or group tn-node"
	}
	chain input {
		type filter hook input priority filter; policy accept;
		iifname != "lo" tcp dport $port counter reject with tcp reset comment "tn-engine: loopback only"
	}
}
EOF
}

# tn_fw_write FILE NODE_UID NODE_GID PORT: write the ruleset (root 0644, no secrets),
# replaced in one rename after `nft -c` accepts it. Fails without touching FILE if nft
# refuses it.
tn_fw_write() {
  local file="$1" uid="$2" gid="$3" port="$4" tmp
  install -d -m 755 "$(dirname "$file")" || return 1
  tmp="$(mktemp "$(dirname "$file")/.tn-node.nft.XXXXXX")" || return 1
  if ! tn_fw_render "$uid" "$gid" "$port" >"$tmp" ||
     ! "$NFT" -c -f "$tmp" ||
     ! chmod 644 "$tmp" ||
     ! mv -f "$tmp" "$file"; then
    rm -f "$tmp"
    return 1
  fi
}

# tn_fw_loaded PORT: true if the table is loaded and holds the output rule for PORT.
tn_fw_loaded() {
  local out
  out="$("$NFT" list table "$TN_FW_FAMILY" "$TN_FW_NAME" 2>/dev/null)" || return 1
  # nft may print the uid and gid as names ("tn-node") or numbers
  grep -qE "tcp dport $1 meta skuid != [^ ]+ meta skgid != [^ ]+ .*reject with tcp reset" <<<"$out"
}

# tn_fw_remove: delete the table if it is there; nothing else.
tn_fw_remove() {
  [[ -x "$NFT" ]] || command -v "$NFT" >/dev/null 2>&1 || return 0
  "$NFT" list table "$TN_FW_FAMILY" "$TN_FW_NAME" >/dev/null 2>&1 || return 0
  "$NFT" delete table "$TN_FW_FAMILY" "$TN_FW_NAME"
}
