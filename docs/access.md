<!-- github-only -->
<table><tr>
<td align="center"><a href="index.md">Docs</a></td>
<td align="center"><a href="install.md">Install</a></td>
<td align="center"><a href="accounts.md">Accounts</a></td>
<td align="center"><b>Access</b></td>
<td align="center"><a href="security.md">Security</a></td>
<td align="center"><a href="acl.md">Access rule</a></td>
<td align="center"><a href="development.md">Development</a></td>
</tr></table>
<!-- /github-only -->

# Access: routes, tokens and scopes

`tn-node` is the node's only door. It works out who is calling, checks the scope, and passes
the request on unchanged:

| Path | Goes to |
|------|---------|
| `/engine/api/*` (WebSocket: `/engine/api/ws`) | The engine's own API, unchanged (except the deny list below) |
| `/node/status` | Node and engine versions, health, tailnet name |
| `/node/accounts/*`, `/node/credentials/*`, `/node/engine/restart` | Exchange accounts (see [Exchange accounts](accounts.md)) |
| `/node/tokens` | Make, list and revoke tokens (owner only) |

Deprecated aliases, kept until the Terminal moves to the prefixes: `/api/*` is
`/engine/api/*`, `/api/node/*` is `/node/*`, and `/status` (public, see below) is
`/node/status`.

## Who is the owner

The owner is one Tailscale login, `owner_login` in
`/etc/tn-node/node.toml`: the login that approved the machine at install, or the one given
with `--owner-login` (needed when the machine was logged in with a tagged auth key, since a
tagged machine belongs to no user; without it the node works with tokens only). A request
is the owner's when it comes from an allowed origin (the Terminal) **and** `tailscale
serve` says it was sent from a device logged in as that login: serve adds a
`Tailscale-User-Login` header to requests from users' devices, removes any copy the client
sent, and adds none for tagged devices. `tn-node` listens on loopback only (it refuses to
start otherwise), so from the tailnet the header can only come from serve. The Origin
header alone proves nothing (any program on the tailnet can send one); a request with an
allowed origin but no owner login is `401`. Anyone with a shell on the node itself can reach
`127.0.0.1` and is trusted like root there.

## Who is calling

The owner (above) may do everything. Anything else (curl, scripts, AI
agents, the Terminal opened as another login or from a tagged device) sends
`Authorization: Bearer tn_tok_...`; a request with a token gets the token's scopes, even
from an allowed origin. No token and not the owner: `401`. A wrong, revoked or expired token: `401`. A token
without the scope: `403` with `{"error": ..., "needs": [...]}`. A foreign origin: `403`.
Only `/status` answers without either (the installer and `tn node status` use it; it shows
no secrets).

## Scopes

| Scope | Allows |
|-------|--------|
| `read` | `GET`/`HEAD` on `/engine/api/*` (and its WebSocket), `/node/status`, the account list. No writes at all. |
| `trade` | `read` on the engine, plus writes on `/engine/api/*`: apply, pause, resume and delete stacks (with `?confirm=`), restart tasks. |
| `accounts` | `/node/status`, the account list, and account changes plus the engine restart. |

Tokens cannot make, list or revoke tokens. **Never passed on, for anyone (the owner
included):** loading code into the engine (`POST /api/processes`), stacks made of raw
`tasks`, task purge, log deletes and task runs or restarts with new parameters, deleting a
stack with `release`, the engine's debug, simulator, metrics and streams endpoints, and its
web UI. Odd paths (`..`, encoded slashes) get `400`.

## Making a token

In the Terminal (owner), or on the machine:

```bash
sudo tn node token create --name my-agent --scope read               # prints the token once
sudo tn node token create --name bot --scope read,trade --expires-days 90
sudo tn node token list                                              # never shows tokens
sudo tn node token revoke my-agent                                   # by name or id; at once
```

Over HTTP (owner only): `POST /node/tokens` `{"name", "scopes": [...], "expires_days"?}`
returns the token once; `GET /node/tokens` lists name, scopes, created, last use and
expiry; `DELETE /node/tokens/{id}` revokes. Tokens do not expire unless you set
`expires_days`. The node keeps only a SHA-256 hash of each token, in
`/var/lib/tn-node/tokens.json` (owned by `tn-node`, mode 600).

```bash
NODE=https://<machine>.<tailnet>.ts.net
TOKEN=tn_tok_...                         # from `tn node token create`
curl -H "Authorization: Bearer $TOKEN" $NODE/engine/api/tasks                 # read
curl -H "Authorization: Bearer $TOKEN" -X PUT -H 'content-type: application/json' \
  -d '{"kind": "maker", "params": {}}' "$NODE/engine/api/stacks/s1"           # trade (plan)
curl -H "Authorization: Bearer $TOKEN" -X PUT -H 'content-type: application/json' \
  -d '{"kind": "maker", "params": {}}' "$NODE/engine/api/stacks/s1?confirm=<code>"  # apply
curl -H "Authorization: Bearer $TOKEN" $NODE/node/status
```

<!-- next -->

---

← [Exchange accounts](accounts.md) · **Next:** [Security](security.md) →

<!-- /next -->
