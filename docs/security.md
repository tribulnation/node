<!-- github-only -->
<table><tr>
<td align="center"><a href="index.md">Docs</a></td>
<td align="center"><a href="install.md">Install</a></td>
<td align="center"><a href="accounts.md">Accounts</a></td>
<td align="center"><a href="access.md">Access</a></td>
<td align="center"><b>Security</b></td>
<td align="center"><a href="acl.md">Access rule</a></td>
<td align="center"><a href="development.md">Development</a></td>
</tr></table>
<!-- /github-only -->

# Security

How the node is put together so that only you can drive your engine. To report a
vulnerability, see [SECURITY.md](../SECURITY.md).

- **No open ports.** The engine and `tn-node` listen on `127.0.0.1` only (and `tn-node` on
  a unix socket only root can reach). The only way in is `tailscale serve`, which only
  devices in your tailnet can reach. To limit it
  further (only your own devices, only port 443), see [the ACL guide](acl.md).
- **Your browser talks to your node.** The Terminal page in your browser calls your node
  directly over your tailnet. Tribulnation's servers do not see this traffic and cannot
  reach your node.
- **The browser check and tokens.** `tn-node` treats browser requests from the pages in
  `allowed_origins` (by default the Terminal) as the owner only when `tailscale serve` says
  they come from the owner's Tailscale login, only on the socket `tailscale serve` connects
  to, and never for a request from the node itself; local programs on `127.0.0.1:8795` need
  a token like everyone else (see [Who is the owner](access.md#who-is-the-owner)). Port
  8795 is above 1024, so while `tn-node` is stopped another user on the node could listen
  on it and read the tokens local programs send there; if other people have logins on the
  node, don't leave local programs calling it while `tn-node` is down. Any other
  website gets `403`, so a random page you visit cannot drive your engine. Everything else
  (curl, scripts, AI agents on your tailnet) needs a token, and gets only its scopes (see
  [Access](access.md)).
- **Programs on the node.** `tn-engine` itself listens on `127.0.0.1:312` with no login,
  so a firewall rule stops other programs on the node from going around `tn-node` (and its
  scopes and deny list) to the engine. The installer loads an nftables table of its own,
  `inet tn_node` (`/etc/tn-node/nft/tn-node.nft`, loaded at boot by `tn-firewall.service`):
  only sockets of user `tn-node` or of group `tn-node` may open TCP connections to port 312
  through loopback (`127.0.0.1`, `::1` or the machine's own addresses); any other user gets
  a TCP reset ("connection refused"), and the port is refused from every other interface
  too. The engine's legitimate clients are `tn-node` (every engine request, including the
  owner's through the door socket) and `tn-ctl` (root with group `tn-node`: its health
  check after an engine restart); the installer itself asks `tn-node`, not the engine.
  - **Plain root is refused too.** A daemon running as root that forwards connections to
    localhost would otherwise carry anyone to the engine. `tailscaled` does exactly that in
    userspace-networking mode (`--tailscale-userspace`, or automatically without
    `/dev/net/tun`): a tailnet device's connection to the node's Tailscale address and a
    port is dialled on to `127.0.0.1` and that port, as root. To reach the engine yourself
    as root, add the group: `sudo -g tn-node curl http://127.0.0.1:312/api/health`. Root can
    still change the firewall, read the engine's files or run anything as `tn-node`, so run
    only programs you trust as root on the node.
  - **The port is below 1024**, so only root can bind it: no other user can take it while
    the engine restarts and answer `tn-node` in the engine's place. `tn-engine.service`
    gives the engine `CAP_NET_BIND_SERVICE` (its only capability) for that. The installer
    warns if `net.ipv4.ip_unprivileged_port_start` has been lowered to 312 or below, which
    would undo this. Nodes installed by 0.2.0 or earlier used port 3121; a rerun of
    `tn node install` moves them.
  - **Fail safe.** `tn-engine.service` requires `tn-firewall.service`, so the engine does not
    start if the table cannot be loaded. The table is the only thing it touches: ufw,
    Docker and Tailscale keep their own tables and chains. A restart of `nftables.service`
    (its stock `/etc/nftables.conf` flushes the whole ruleset; a package upgrade restarts it if it is running)
    restarts `tn-firewall` after it and so `tn-engine`, and a reload of it reloads
    `tn-firewall`; a stop of it stops both. If something else flushes the whole ruleset
    (`nft flush ruleset`), the rule is gone until you run `sudo systemctl reload tn-firewall`
    (a reload does not restart the engine; a restart or stop of `tn-firewall` restarts or
    stops `tn-engine` with it). Check it with `sudo nft list table inet tn_node`.
- **What `tn-node` refuses.** Engine requests pass through unchanged, apart from a deny
  list in [`src/tribulnation/node/rules.py`](../src/tribulnation/node/rules.py) that no one
  gets through, the owner included:
  - loading new code into the engine (`POST /api/processes`), which would let anyone on the
    tailnet run arbitrary code;
  - stacks made of raw `tasks` and task restarts with new parameters, so only the
    strategies the engine already knows can run;
  - deleting a stack with `release=true` (which leaves its tasks running unmanaged),
    purging tasks and deleting logs;
  - the engine's debug, simulator and metrics endpoints and its built-in web UI.

  It also rejects odd paths (`..`, encoded slashes), and it records every change in the
  engine's audit log as actor `tn-node`, whatever the client says.
- **Separation.** The engine and `tn-node` run as separate users with systemd sandboxing
  (read-only system, private `/tmp`, no new privileges). Only `tn-engine` (and the
  `tn-ctl` helper, as root) can read the engine's secrets. `tn-node` can only talk to the
  machine itself, and it changes accounts or restarts the engine only by queuing a request
  that `tn-ctl` validates. The engine cannot reach the cloud metadata address
  (`169.254.169.254`).

<!-- next -->

---

← [Access: routes, tokens and scopes](access.md) · **Next:** [Optional: isolate the node with a Tailscale access rule](acl.md) →

<!-- /next -->
