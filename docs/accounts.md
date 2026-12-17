<!-- github-only -->
<table><tr>
<td align="center"><a href="index.md">Docs</a></td>
<td align="center"><a href="install.md">Install</a></td>
<td align="center"><b>Accounts</b></td>
<td align="center"><a href="access.md">Access</a></td>
<td align="center"><a href="security.md">Security</a></td>
<td align="center"><a href="acl.md">Access rule</a></td>
<td align="center"><a href="development.md">Development</a></td>
</tr></table>
<!-- /github-only -->

# Exchange accounts

The Terminal's `/execution/accounts` page adds and removes the engine's exchange accounts
through `tn-node`. The engine reads its accounts once, when it starts, so changes are
staged first and nothing restarts until you apply them: one apply takes every waiting
change in one engine restart. Restarting stops every running task (each cancels its open
orders, up to 75 s) and starts the engine on the new accounts; if it does not come up
healthy, the previous config is put back, the engine is started on it again, and the
changes stay waiting (with the reason) until you fix, apply or discard them.

| Venue ids                            | How the key is made |
|--------------------------------------|---------------------|
| `hyperliquid`, `hyperliquid_testnet` | The node generates an agent (API) wallet; you approve it with your wallet (`approveAgent`). It can trade, not withdraw. |
| `aster`, `aster_testnet`             | The node generates an agent wallet; you approve it with your wallet (`registerAndApproveAgent`, perps only, no withdrawals). |
| `lighter`, `lighter_testnet`         | You create an API key on Lighter and paste the account index, API key index and private key. |
| `evedex`                             | You paste an API key from EVEDEX, and the wallet's private key if the engine should place orders (see the note below). |

Note on EVEDEX: placing orders on EVEDEX needs the wallet's private key stored on the node.
Use a dedicated wallet that holds only what you trade with.

The engine trades a venue only if its connector is installed (`tribulnation-sdk[<venue>]` in
`/opt/tn/engine`); the node refuses accounts for venues without one (`409`).

Generated private keys are made on the machine and never leave it. Keys you paste are sent
once, over your tailnet, and are never shown again: the API returns addresses, indexes and
which secret fields are set, never their values.

| Endpoint | What it does |
|----------|--------------|
| `GET /node/credentials` | Accounts with venue, label, public identifiers, which secret fields are set, `status` (`applied` or `pending`) and `pending` (`add`, `replace`, `delete` or null), whether the engine lists markets for each; top-level `pending_count`, `last_apply` (`result`, `reason`), and which venues the engine has a connector for. |
| `POST /node/credentials/{venue}/generate` | `{"label", "owner", "valid_days"?}` for Hyperliquid and Aster: makes the agent key (staged), returns its address and the payload your wallet signs. |
| `PUT /node/credentials/{venue}/{label}` | Lighter: `{"account_index", "api_key_index", "api_private_key"?}`; EVEDEX: `{"api_key"?, "private_key"?}` (a secret left out keeps its current value). Hyperliquid: an agent key approved elsewhere (`tn accounts`), `{"owner", "network", "private_key", "agent_address"?, "agent_name"?, "expires_at_ms"?}`; the owner must be a valid EIP-55 address (or all one case), the network must match the venue, and `agent_address` must match the key. Staged. |
| `PUT /node/credentials/{venue}/{label}?dry_run=true` | Stages nothing. `200 {"dry_run": true, "ok": true, "replaces"}` if the same `PUT` would be staged (token scope, venue, label free, connector installed), else the error the `PUT` would get. The body may be empty or carry the public fields to check (`owner`, `network`). Clients call it before asking a venue for a key. |
| `DELETE /node/credentials/{venue}/{label}` | Removes an account. Staged. |
| `POST /node/credentials/apply` | `{}` or no body. Applies every waiting change in one engine restart (none if nothing waits). `200` with `"result": "applied"`, or `502` with `"result": "rolled_back"` and the `reason`. |
| `POST /node/credentials/discard` | `{}` or no body. Drops every waiting change; the engine keeps running as it is. |
| `POST /node/engine/restart` | `{}`. Applies what waits and restarts the engine even when nothing does. |

`PUT`, `DELETE` and `generate` never restart the engine unless called with `?apply=true`
(then the answer carries the apply result in `apply`). Their answers include
`pending_count`. `/node/accounts/...` is the same as `/node/credentials/...` (the older
name); the old `/api/node/accounts/...` paths still work but are deprecated. The write
endpoints need the owner (the Terminal in your browser) or a token with the `accounts`
scope, and `Content-Type: application/json`.

On the node itself, as root:

```bash
sudo tn node credentials list      # accounts, what waits, the last apply
sudo tn node credentials apply     # one engine restart; exit 2 when rolled back
sudo tn node credentials discard
```

How it works: `tn-node` has no privileges and cannot read the engine's files. It drops each
request as a file in its own `/var/lib/tn-node/requests`; the `tn-ctl.path` unit starts
`tn-ctl.service`, a sandboxed root helper that checks the request, keeps staged accounts in
`/var/lib/tn-ctl` (secrets readable by root only), and on apply writes one marked block at
the end of `engine.toml` and of `/etc/tn-engine/credentials.env` (the rest of both files
stays yours). During the restart `/var/lib/tn-ctl/backup` holds the previous files, which
go back if the engine does not come up healthy; once it does, the backup is replaced by the
new files, so a deleted account's keys are gone from the node after the restart that
removed it. Logs: `journalctl -u tn-ctl`.

This store and helper are interim: once the engine has its own accounts API, credentials
move there.

<!-- next -->

---

← [Install](install.md) · **Next:** [Access: routes, tokens and scopes](access.md) →

<!-- /next -->
