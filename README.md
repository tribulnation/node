# Tribulnation Node

> Run the Tribulnation trading engine on your own Ubuntu machine, reachable only over your Tailscale network, and control it from the Terminal in your browser.

The installer sets up the [engine](https://github.com/tribulnation/engine) (`tn-engine`), a small gatekeeper in front of it (`tn-node`), and [Tailscale](https://tailscale.com). The machine opens no ports to the internet: your browser talks to it directly over your tailnet, and Tribulnation's servers never connect to it. Only the requests the Terminal needs get through `tn-node`; scripts and AI agents use scoped tokens.

## Requirements

- Ubuntu 24.04 with at least 1 GB of RAM (a small cloud VM works) and `sudo`.
- A Tailscale account (the free plan is enough) with **MagicDNS** and **HTTPS Certificates** turned on in its [DNS settings](https://login.tailscale.com/admin/dns).
- The computer you use the Terminal on, logged in to the same tailnet.

## Quick Start

On the machine, install the `tn` command from PyPI and run the installer:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh && . "$HOME/.local/bin/env"   # uv, if you don't have it
uv tool install --python 3.12 tribulnation-node   # or: pipx install tribulnation-node && pipx ensurepath, then open a new shell
tn node install
```

`tn node install` runs the installer as root through `sudo` (plain `sudo tn ...` would not find a `tn` installed for your user). Its options are in [Install](docs/install.md#options).

Or, in one line:

```bash
curl -fsSL https://raw.githubusercontent.com/tribulnation/node/main/install.sh | sudo bash
```

The installer stops once to print a Tailscale login link; open it and approve the machine. At the end it prints your node's address, for example `https://my-vm.tailnet-name.ts.net`. In the Terminal, go to `/execution`, add a node and paste that address.

On the node, the commands are under `tn node`:

```bash
tn node status                                         # versions, engine health, tailnet name
sudo tn node token create --name my-agent --scope read # a token for a script or agent
sudo tn node credentials list                          # exchange accounts and pending changes
```

`tn-node` is the name of the service (its systemd unit, system user and folders). The package also installs a `tn-node` command, which the units run; it does the same as `tn node`, so you can ignore it.

## Documentation

- [Overview](docs/index.md): what the node is and the three services it runs
- [Install](docs/install.md): requirements, installer options, unattended installs, updating, uninstalling, files
- [Exchange accounts](docs/accounts.md): adding venue accounts from the Terminal, the endpoints, `tn node credentials`
- [Access](docs/access.md): routes, the owner, tokens and scopes, `tn node token`
- [Security](docs/security.md): what is exposed, who counts as the owner, the engine firewall, what `tn-node` refuses, how the services are separated
- [Tailscale access rule](docs/acl.md): optionally isolate the node in a shared tailnet
- [Development](docs/development.md): tests, CI and releases

Early (0.x): routes, config files and installer options may still change between minor versions. Report bugs in the [issue tracker](https://github.com/tribulnation/node/issues) and security problems as described in [SECURITY.md](SECURITY.md). Licensed under [MIT](LICENSE).
