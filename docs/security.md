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

- **No open ports.** The engine and `tn-node` listen on `127.0.0.1` only. The only way in
  is `tailscale serve`, which only devices in your tailnet can reach. To limit it
  further (only your own devices, only port 443), see [the ACL guide](acl.md).
- **Your browser talks to your node.** The Terminal page in your browser calls your node
  directly over your tailnet. Tribulnation's servers do not see this traffic and cannot
  reach your node.
- **The browser check and tokens.** `tn-node` treats browser requests from the pages in
  `allowed_origins` (by default the Terminal) as the owner only when `tailscale serve` says
  they come from the owner's Tailscale login (see [Who is the owner](access.md#who-is-the-owner)). Any other website
  gets `403`, so a random page you visit cannot drive your engine. Everything else (curl, scripts, AI
  agents on your tailnet) needs a token, and gets only its scopes (see [Access](access.md)).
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
