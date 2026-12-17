<!-- github-only -->
<table><tr>
<td align="center"><b>Docs</b></td>
<td align="center"><a href="install.md">Install</a></td>
<td align="center"><a href="accounts.md">Accounts</a></td>
<td align="center"><a href="access.md">Access</a></td>
<td align="center"><a href="security.md">Security</a></td>
<td align="center"><a href="acl.md">Access rule</a></td>
<td align="center"><a href="development.md">Development</a></td>
</tr></table>
<!-- /github-only -->

# Tribulnation node

A Tribulnation node runs the [Tribulnation engine](https://github.com/tribulnation/engine)
on your own Ubuntu machine, so you can control it from the Terminal's `/execution` page in
your browser.

The machine opens no ports to the internet. It is reachable only over your own
[Tailscale](https://tailscale.com) network (your "tailnet"), and your browser talks to it
directly. Tribulnation's servers never connect to it.

The install sets up three services (and `tn-firewall`, which keeps other programs on the
machine away from the engine):

| Service      | What it does                                                                 |
|--------------|------------------------------------------------------------------------------|
| `tailscaled` | Joins the machine to your tailnet and serves `https://<machine>.<tailnet>.ts.net`. |
| `tn-engine`  | The trading engine ([`tribulnation-engine`](https://pypi.org/project/tribulnation-engine/)), on `127.0.0.1:312`; only `tn-node` may connect to it. |
| `tn-node`    | A small gatekeeper in front of the engine, on `/run/tn-node/door.sock` (for `tailscale serve`) and `127.0.0.1:8795` (tokens only). Only the requests the Terminal needs get through. |

## `tn node` and `tn-node`

You run the node's commands as `tn node ...` (`tn node status`, `tn node token ...`,
`tn node credentials ...`), the same `tn` launcher the engine uses for `tn engine ...`.
`tn-node` is only the name of the service: its systemd unit, its system user, its folders
(`/etc/tn-node`, `/var/lib/tn-node`) and the entry point the systemd units run.

## Pages

- [Install](install.md): requirements, the installer and its options, unattended installs, updates, uninstalling, files
- [Exchange accounts](accounts.md): adding venue accounts from the Terminal, the endpoints, `tn node credentials`
- [Access](access.md): routes, the owner, tokens and scopes, `tn node token`
- [Security](security.md): what is exposed, the engine firewall, what `tn-node` refuses, how the services are separated
- [Tailscale access rule](acl.md): optionally isolate the node in a shared tailnet
- [Development](development.md): tests, checks, CI and releases

<!-- next -->

---

**Next:** [Install](install.md) →

<!-- /next -->
