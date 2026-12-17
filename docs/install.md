<!-- github-only -->
<table><tr>
<td align="center"><a href="index.md">Docs</a></td>
<td align="center"><b>Install</b></td>
<td align="center"><a href="accounts.md">Accounts</a></td>
<td align="center"><a href="access.md">Access</a></td>
<td align="center"><a href="security.md">Security</a></td>
<td align="center"><a href="acl.md">Access rule</a></td>
<td align="center"><a href="development.md">Development</a></td>
</tr></table>
<!-- /github-only -->

# Install

## Requirements

- A machine running **Ubuntu 24.04** with at least **1 GB of RAM** (a small cloud VM works).
  You need root access (`sudo`).
- A **Tailscale account** (the free plan is enough). In the
  [DNS settings](https://login.tailscale.com/admin/dns) of your tailnet, turn on
  **MagicDNS** and **HTTPS Certificates**. The installer checks this and tells you if
  one is off.
- A Tailscale version whose `tailscale serve` accepts a `unix:` socket target (the
  installer checks the result and stops with an error if it doesn't; update Tailscale and
  rerun).
- The computer you use the Terminal on must be in the same tailnet (install Tailscale
  there and log in with the same account).

## Run the installer

On the machine, install the `tn` command from PyPI with [uv](https://docs.astral.sh/uv/)
(or [pipx](https://pipx.pypa.io/)) and run the installer:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh && . "$HOME/.local/bin/env"   # uv, if you don't have it
uv tool install --python 3.12 tribulnation-node   # or: pipx install tribulnation-node && pipx ensurepath, then open a new shell
tn node install
```

`--python 3.12` keeps uv on the Python the node is tested with (on a machine without a
system Python it would otherwise download the newest one, for which some dependencies have
no prebuilt packages yet). `tn node install` runs the installer that ships in the package as root, through `sudo`: it
asks for your password if `sudo` does. (`sudo tn node install` works too wherever root finds
`tn`, for example as root, but a `tn` that uv or pipx installed for your user lives in
`~/.local/bin`, which `sudo` does not search.) Options go after it:
`tn node install --no-tailscale`.

Or, in one line:

```bash
curl -fsSL https://raw.githubusercontent.com/tribulnation/node/main/install.sh | sudo bash
```

That script downloads a pinned uv (checking its SHA-256) and runs `tn node install` from the
`tribulnation-node` version it names, on PyPI. Pass options after `bash -s --`:
`curl -fsSL .../install.sh | sudo bash -s -- --no-tailscale`. The whole script runs only once
it is fully downloaded.

Either way the node itself is installed from PyPI into `/opt/tn/node`, at the version of the
package that runs the installer.

### From a checkout (contributors)

To install the code of a checkout, run `install.sh` from it; it installs `tn-node` from that
folder instead of PyPI:

```bash
sudo apt-get update && sudo apt-get install -y git
git clone https://github.com/tribulnation/node.git && cd node && sudo ./install.sh
```

### After the installer starts

The script stops once to print a Tailscale login link. Open it in your browser and approve
the machine. At the end it prints your node's address, for example
`https://my-vm.tailnet-name.ts.net`.

### What you will see

The installer works in 16 numbered steps (13 with `--no-tailscale`) and prints how long each
took. While a step runs, a line shows the seconds so far and the latest thing it is doing
(the package being downloaded, for example), so it is never quiet for more than about
5 seconds. A typical run takes 1 to 3 minutes:

```text
Installing a Tribulnation node (engine 0.14.1) in 16 steps.
Full log: /var/log/tn-install.log

[1/16] Installing base packages (curl, ca-certificates, nftables)
      already installed
      done in 0 s

[2/16] Creating system users tn-engine and tn-node
      done in 0 s
...
[5/16] Installing the engine (tribulnation-engine 0.14.1)
      downloading and installing tribulnation-engine 0.14.1 and its connectors… 5 s  Resolved 107 packages in 1.11s
      done in 9 s
...
[15/16] Logging this machine in to your tailnet

      Open this link in your browser and approve this machine:

        https://login.tailscale.com/a/...

      waiting for you to approve this machine in the browser… 25 s
```

- **On a new machine it may first wait for Ubuntu's automatic updates.** Right after the
  first boot, Ubuntu installs security updates in the background and holds the package
  manager for a few minutes. The installer then shows
  `Waiting for Ubuntu's automatic updates to finish (normal on a new machine)… 45 s` and
  goes on by itself once they are done (it gives up after 30 minutes and says what to check).
- **In a terminal** the progress line updates in place. **Without one** (cloud-init, `ssh`
  without `-t`, output piped to a file) it prints plain lines instead, one every 5 seconds
  while a step runs, and repeats the Tailscale login link once a minute while it waits.
- **The full output** of every command goes to `/var/log/tn-install.log` (readable by root
  only; auth keys are never written to it). If a step fails, the installer names the step,
  prints the last 20 lines of the log and its path.

### Options

| Option                   | Meaning                                                                 |
|--------------------------|-------------------------------------------------------------------------|
| `--engine-version X.Y.Z` | Engine version to install (default: the version this release was tested with). |
| `--origin URL`           | A web page allowed to use the node from the browser (`https://host[:port]`, no path). Repeat it for several. It replaces the default list, so list the Terminal too: `--origin https://app.tribulnation.com --origin https://other.example`. Later runs without `--origin` keep your list; to go back to the default, run again with `--origin https://app.tribulnation.com`. |
| `--no-tailscale`         | Skip Tailscale (for testing; the node is then reachable only from the machine itself). |
| `--tailscale-authkey-file PATH` | Log in to the tailnet with an auth key read from this file instead of the login link (see [Automation](#automation)). |
| `--hostname NAME`        | The machine's name on your tailnet (`NAME.<tailnet>.ts.net`). Default: the machine's hostname, except a default one (`localhost`, as on a rebuilt Linode, `localhost.localdomain`, `ubuntu`, `debian`, empty): then `tn-node`, and the OS hostname is set to `tn-node` too. If the name is taken in your tailnet, Tailscale adds `-1`; the address printed at the end is the real one. |
| `--owner-login LOGIN`    | The Tailscale login of the node's owner (`you@example.com`, `you@github`). Default: the login that approved the machine; needed for a tagged machine (see [Who is the owner](access.md#who-is-the-owner)). Later runs keep it. |
| `--node-source DIR`      | Install `tn-node` from this checkout instead of PyPI (for contributors; `sudo ./install.sh` in a checkout passes it for you, see [From a checkout](#from-a-checkout-contributors)). |
| `--tailscale-userspace`  | Run `tailscaled` with its own userspace network stack. Chosen automatically when `/dev/net/tun` is missing (most containers). |

### Automation

To install without anyone at the keyboard (a provisioning script, a test machine), create an
[auth key](https://login.tailscale.com/admin/settings/keys) in the Tailscale admin console
(for throwaway machines: **Ephemeral** and **Pre-approved**, so the machine leaves the tailnet
on its own once it goes offline), save it in a file only root can read, and pass the file:

```bash
sudo install -m 600 /dev/null /root/ts-authkey && sudo nano /root/ts-authkey   # paste tskey-...
tn node install --tailscale-authkey-file /root/ts-authkey --hostname my-node
```

The installer refuses a key file that others can read (`chmod 600` it), never prints the key,
and hands it to `tailscale up --auth-key=file:PATH`, so it does not appear in the process list
either. If there is no `--tailscale-authkey-file`, a `TS_AUTHKEY` environment variable is used
instead (with `TS_AUTHKEY` exported, `tn node install` passes it through `sudo`; with the
one-line install, use `... | sudo --preserve-env=TS_AUTHKEY bash`). It goes through a temporary 0600 file,
deleted right after. If the key is wrong, expired, revoked or a one-off key already used,
the script stops with an error. When the machine is already logged in, the key is not used
(`--hostname` is still applied). Without a key the login link stays the default.

Containers usually have no `/dev/net/tun`. The installer then sets
`FLAGS="--tun=userspace-networking"` in `/etc/default/tailscaled`: Tailscale runs its own
network stack, and `tailscale serve` still publishes `tn-node` on the tailnet over HTTPS.
(With `/dev/net/tun` and the `NET_ADMIN` capability, the normal mode works too.)

### What the installer does

1. Installs `curl` and `nftables` if they are missing (waiting first if Ubuntu's automatic
   updates hold the package manager), then creates two system users, `tn-engine` and `tn-node`, with no
   login shell.
2. Downloads a pinned version of [uv](https://docs.astral.sh/uv/) and checks its SHA-256.
3. Installs a pinned Python and the pinned engine version, with its `strategies` extra and
   pinned exchange connectors
   (Hyperliquid, dYdX, Aster, Lighter, EVEDEX: `tribulnation-sdk[aster,lighter,evedex,...]`),
   in `/opt/tn/engine-<version>-<id>` (linked as `/opt/tn/engine`), and `tribulnation-node`
   at the installer's own version from PyPI in `/opt/tn/node` (linked as `/usr/local/bin/tn`). The libraries they depend on are not locked: each install takes the
   newest versions their version ranges allow on PyPI that day.
4. Writes the engine config to `/var/lib/tn-engine/engine.toml` (only the first time),
   `/etc/tn-engine/credentials.env` for secrets (owned by root, readable by the
   `tn-engine` group, mode 640; loaded by `tn-engine.service`), and the `tn-node` config to
   `/etc/tn-node/node.toml`. On a node set up before this file existed, it moves the
   secrets from `/var/lib/tn-engine/.env` into it and leaves `.env` empty. On a node
   installed by 0.2.0 or earlier, it moves the engine from port 3121 to 312 in
   `engine.toml` (the `[daemon]` port only) and restarts the engine; any other port there
   stops the installer, since `tn-node` and the firewall expect 312.
5. Writes the engine firewall, `/etc/tn-node/nft/tn-node.nft`: an nftables table of its
   own, `inet tn_node`, that lets only user or group `tn-node` connect to the engine's port
   (see [Security](security.md)).
6. Installs the systemd units `tn-firewall`, `tn-engine`, `tn-node`, `tn-ctl.service` and
   `tn-ctl.path`, reloads systemd, enables `tn-ctl.path` (the root helper for account
   changes, see [Exchange accounts](accounts.md)), loads the firewall (`tn-firewall`;
   `tn-engine` does not start without it), then starts `tn-engine` and `tn-node` and
   waits until the engine reports healthy.
7. Installs Tailscale from its official apt repository (userspace networking when there is
   no `/dev/net/tun`), runs `tailscale up` (the login link, or the auth key), checks MagicDNS
   and HTTPS, then runs
   `tailscale serve --bg --https=443 unix:/run/tn-node/door.sock` so that `tn-node`'s door
   socket is published on your tailnet with a real HTTPS certificate (a rerun moves an
   older install's `http://127.0.0.1:8795` target there, with `--no-tailscale` too), and fetches that certificate
   right away (`tailscale cert`) so the first request is fast. It writes the tailnet name
   into `node.toml` (`tailscale_dns_name`, the fallback for `/status` when tailscaled does
   not answer) and checks that `GET /status` reports it.

Running the script again is safe: it keeps your engine config and data, restarts the
engine only when its version (or its port) changes, and always restarts `tn-node` (a second or two
without the node; the engine keeps running).

The engine starts empty: no exchange accounts and no strategies. Add accounts from the
Terminal (see [Exchange accounts](accounts.md)); accounts you write in `engine.toml`
by hand keep working and are listed too.

systemd allows the engine 10 starts in 30 minutes (crash restarts and manual restarts
both count), then stops trying so a crash loop does not run forever. If
`systemctl status tn-engine` shows `start-limit-hit`, fix the cause and run:

```bash
sudo systemctl reset-failed tn-engine && sudo systemctl start tn-engine
```

## Connect it in the Terminal

1. Open the Terminal and go to `/execution`.
2. Add a node and paste the address the installer printed (`https://<machine>.<tailnet>.ts.net`).
3. The page checks `GET /status` on your node from your browser and shows the engine state.

## Check that it runs

```bash
systemctl status tn-engine tn-node       # both should be "active (running)"
sudo curl --unix-socket /run/tn-node/door.sock http://localhost/status   # the socket tailscale serve uses
sudo nft list table inet tn_node         # the engine firewall
journalctl -u tn-engine -f               # engine logs
journalctl -u tn-node -f                 # gatekeeper logs
tn node status                           # the node's /status, from the machine
curl https://<machine>.<tailnet>.ts.net/status   # from any device on your tailnet
```

`/status` returns the node and engine versions, whether the engine is healthy, uptime,
and the machine's tailnet name.

Tailscale node keys expire after about 180 days by default, and the machine then drops off
your tailnet until you log it in again. To avoid that, open the
[Machines page](https://login.tailscale.com/admin/machines), pick the machine and choose
**Disable key expiry**.

## Update

Upgrade the package, then run the installer again (add `--engine-version X.Y.Z` for an engine
other than the one the release pins):

```bash
uv tool upgrade tribulnation-node && tn node install     # or: pipx upgrade tribulnation-node
```

or run the one-line install again. From a checkout: `git pull && sudo ./install.sh`.

The new engine goes into its own folder, the engine restarts on it, and the old folder is
removed. On stop, the engine cancels its open orders (it has up to 75 seconds). If the new
version cannot be installed (for example, it does not exist), the script stops with an
error and the old engine keeps running untouched.

If an update stops partway (for example on the MagicDNS or HTTPS check), the Terminal can
get `401` until you run the installer again: from 0.2.1 the owner login only counts on
`tn-node`'s socket, and `tailscale serve` is moved to it in the last step.

## Uninstall

```bash
tn node uninstall           # removes the services and programs, keeps /var/lib/tn-engine
tn node uninstall --purge   # also deletes the engine config, secrets and database
```

Like `tn node install`, it runs as root through `sudo`. (The `tn` you installed with uv or
pipx stays: `uv tool uninstall tribulnation-node`.)

It turns off `tailscale serve` on port 443 only if it points at the node (the door socket,
or an older install's `127.0.0.1:8795`), and removes the engine firewall (the `inet tn_node`
table and `tn-firewall`) with or without `--purge`; no other nftables table is touched.

Tailscale stays installed. To remove the machine from your tailnet too:
`sudo tailscale logout && sudo apt-get remove -y tailscale`.

## Files

| Path                               | What                                       |
|------------------------------------|--------------------------------------------|
| `/var/lib/tn-engine/engine.toml`   | Engine config (yours to edit; not overwritten, except that an old `[daemon]` port 3121 is moved to 312) |
| `/etc/tn-engine/credentials.env`   | Engine secrets, root:tn-engine, mode 640 (`EnvironmentFile=` of `tn-engine.service`) |
| `/var/lib/tn-engine/.env`          | Empty (older nodes kept secrets here; moved to `credentials.env`) |
| `/var/lib/tn-engine/engine.db`     | Engine state and logs                      |
| `/var/lib/tn-engine/engine.metrics.db` | Engine metrics                         |
| `/var/lib/tn-engine/.cache/`       | Cache files of the engine and its libraries |
| `/var/lib/tn-node/tokens.json`     | API tokens, hashed (tn-node only, mode 600) |
| `/etc/tn-node/node.toml`           | `tn-node` config, no secrets (rewritten by the installer) |
| `/etc/tn-node/nft/tn-node.nft`     | The engine firewall, table `inet tn_node` (rewritten by the installer; loaded by `tn-firewall`) |
| `/run/tn-node/door.sock`           | `tn-node`'s door socket for `tailscale serve` (tn-node only, mode 600, in a 700 folder) |
| `/etc/systemd/system/tn-*`         | The systemd units (`tn-firewall`, `tn-engine`, `tn-node`, `tn-ctl.service`, `tn-ctl.path`) |
| `/opt/tn/`                         | uv, Python, the engine and `tn-node`       |
| `/var/log/tn-install.log`          | Full output of every installer run, root only |

<!-- next -->

---

← [Tribulnation node](index.md) · **Next:** [Exchange accounts](accounts.md) →

<!-- /next -->
