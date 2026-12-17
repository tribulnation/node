<!-- github-only -->
<table><tr>
<td align="center"><a href="index.md">Docs</a></td>
<td align="center"><a href="install.md">Install</a></td>
<td align="center"><a href="accounts.md">Accounts</a></td>
<td align="center"><a href="access.md">Access</a></td>
<td align="center"><a href="security.md">Security</a></td>
<td align="center"><b>Access rule</b></td>
<td align="center"><a href="development.md">Development</a></td>
</tr></table>
<!-- /github-only -->

# Optional: isolate the node with a Tailscale access rule

By default every device in a tailnet can reach every other device. That is fine for a
personal tailnet. If you share your tailnet with other people, or want the node to be
reachable on port 443 only, tag the node and add a rule for it.

## 1. Tag the machine

In your [access controls](https://login.tailscale.com/admin/acls/file), declare the tag:

```jsonc
"tagOwners": {
  "tag:tn-node": ["autogroup:admin"],
},
```

Then, on the node:

```bash
sudo tailscale up --advertise-tags=tag:tn-node
```

(or pick the machine on the Machines page and use **Edit ACL tags**). Tagged machines have
key expiry turned off by default.

## 2. Allow only your devices, only HTTPS

Add a grant so that only you can reach the node, and only on port 443:

```jsonc
"grants": [
  // Your own devices (replace with your login) may open the node over HTTPS.
  {"src": ["you@example.com"], "dst": ["tag:tn-node"], "ip": ["tcp:443"]},

  // ...your other rules...
],
```

Tailscale denies whatever no rule allows. So:

- other people in the tailnet cannot reach the node at all;
- SSH and every other port on the node stay closed over the tailnet;
- the node cannot open connections to your other devices (no rule has it as `src`).

If your policy still has the default "allow all" rule
(`{"src": ["*"], "dst": ["*"], "ip": ["*"]}`), remove or narrow it, or the grant above
changes nothing.

To keep SSH over Tailscale for yourself, add `"tcp:22"` to the `ip` list.

<!-- next -->

---

← [Security](security.md) · **Next:** [Development](development.md) →

<!-- /next -->
