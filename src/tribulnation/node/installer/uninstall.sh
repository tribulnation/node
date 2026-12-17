#!/usr/bin/env bash
# Remove a Tribulnation node installed by `tn node install`.
#
#   sudo tn node uninstall            keeps /var/lib/tn-engine, /etc/tn-engine and /var/lib/tn-ctl (config, secrets, database)
#   sudo tn node uninstall --purge    deletes it too
#
# Tailscale itself stays installed and logged in, if it was installed.
set -euo pipefail

PURGE=0
case "${1:-}" in
  --purge) PURGE=1 ;;
  "") ;;
  *) sed -n '2,7p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
[[ $EUID -eq 0 ]] || { echo "Error: run as root (sudo tn node uninstall)" >&2; exit 1; }
INSTALLER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
unset NFT   # /usr/sbin/nft, as tn-firewall.service uses
# shellcheck source=src/tribulnation/node/installer/lib/firewall.sh
. "$INSTALLER_DIR/lib/firewall.sh"

# Turn off the HTTPS 443 handler only if it is the installer's (the door socket, or an older
# install's 127.0.0.1:8795); any other serve config stays. If tailscaled does not answer,
# say how to do it later.
if ! command -v tailscale >/dev/null; then
  :
elif ! serve_json="$(tailscale serve status --json 2>/dev/null)"; then
  echo "Note: could not read tailscale serve's config (is tailscaled running?). If HTTPS 443 still points at unix:/run/tn-node/door.sock, turn it off later with: sudo tailscale serve --https=443 off" >&2
elif grep -qE '"Proxy": *"(unix:/run/tn-node/door\.sock|http://(127\.0\.0\.1|localhost):8795/?)"' <<<"$serve_json"; then
  tailscale serve --https=443 off >/dev/null 2>&1 || true
fi

for unit in tn-ctl.path tn-ctl.service tn-node.service tn-engine.service tn-firewall.service; do
  systemctl disable --now -q "$unit" 2>/dev/null || true
  rm -f "/etc/systemd/system/$unit"
done
systemctl daemon-reload

# The engine firewall (table inet tn_node) goes with the engine, --purge or not: stopping
# tn-firewall deletes it, and this makes sure (say the unit was gone). No other table is touched.
tn_fw_remove || echo "Warning: could not delete the nftables table $TN_FW_TABLE; delete it with: sudo nft delete table $TN_FW_TABLE" >&2
rm -rf "$(dirname "$TN_FW_FILE")"

[[ "$(readlink /usr/local/bin/tn 2>/dev/null || true)" == /opt/tn/* ]] && rm -f /usr/local/bin/tn
rm -rf /opt/tn /etc/tn-node /var/cache/tn-install /var/lib/tn-node

if [[ $PURGE -eq 1 ]]; then
  rm -rf /var/lib/tn-engine /etc/tn-engine /var/lib/tn-ctl
  userdel tn-engine 2>/dev/null || true
else
  echo "Kept /var/lib/tn-engine, /etc/tn-engine and /var/lib/tn-ctl (engine config, secrets, staged accounts, database). Use --purge to delete them."
fi
userdel tn-node 2>/dev/null || true

echo "Removed tn-node and tn-engine."
if command -v tailscale >/dev/null; then
  cat <<'MSG'
Tailscale is still installed. To remove this machine from your tailnet as well:
  sudo tailscale logout && sudo apt-get remove -y tailscale
MSG
fi
