# EasyTier for UniFi OS (UDM SE / arm64)

This is the offline installer for the UniFi OS `arm64` tarball
(`easytier-unifi_<upstream-version>-<revision>_arm64.tar.gz`). The package root contains
`install.sh`, `easytier.service`, `bin/easytier-core`, `bin/easytier-cli`,
`config.toml.example`, and license/provenance notices under `licenses/`.
This README is not included in the released package.

## Files

- `/data/easytier/bin/easytier-core`, `/data/easytier/bin/easytier-cli`: installed programs
- `/data/easytier/config.toml`: your active configuration (never created or overwritten by the installer)
- `/data/easytier/config.toml.example`: example configuration copied during install
- `/data/easytier/easytier.service`: copy of the unit used by `repair`
- `/etc/systemd/system/easytier.service`: systemd unit registration
- `/data/easytier/state/enabled`: remembered boot-enablement state

`/data` is used to keep configuration and state across ordinary reboots, but
UniFi OS firmware upgrades are not guaranteed to preserve `/data`. Keep your own
backup of `/data/easytier/config.toml` and any secrets before upgrading firmware.

## Offline installation

Copy the tarball to the router, extract it into a temporary directory, and run
the installer as root:

```sh
mkdir -p /tmp/easytier
tar -xzf easytier-unifi_<version>_arm64.tar.gz -C /tmp/easytier
cd /tmp/easytier
sh ./install.sh install
```

Installation places the programs, copies `config.toml.example`, and registers
the systemd unit. It does **not** create an active `config.toml`, and it does
not start or enable the service. Create your own configuration from the
example (the example contains placeholders, never real credentials or public
peers):

```sh
cp /data/easytier/config.toml.example /data/easytier/config.toml
chmod 600 /data/easytier/config.toml
vi /data/easytier/config.toml
```

Then explicitly enable boot startup and/or start it:

```sh
sh ./install.sh enable      # check config and enable at boot (does not start)
sh ./install.sh start       # check config, TUN and core --check-config, then start
sh ./install.sh status
```

## Commands

```sh
sh ./install.sh install     # install, preserving existing config and state
sh ./install.sh upgrade     # replace programs/unit, preserving config and state
sh ./install.sh repair      # restore /etc/systemd/system/easytier.service
sh ./install.sh enable      # enable at boot (requires config)
sh ./install.sh disable     # stop if running and disable at boot
sh ./install.sh start       # requires enablement, config, TUN and --check-config
sh ./install.sh stop
sh ./install.sh restart     # requires enablement, config, TUN and --check-config
sh ./install.sh status
sh ./install.sh uninstall   # remove service and programs, keep /data/easytier data
```

`start` and `restart` require explicit enablement, a readable non-empty
`/data/easytier/config.toml`, a usable `/dev/net/tun`, and a successful
`easytier-core --check-config -c /data/easytier/config.toml` run. The
`systemd` unit also runs `--check-config` in `ExecStartPre` with output
redirected so secrets are not written to the journal.

## Upgrade and rollback

`upgrade` keeps `/data/easytier/config.toml`, secrets, and boot-enablement.
Only a service that was running before the upgrade is restarted. If the
config check, validation, or restart fails, the previous binaries and unit are
restored and the previous running state is recovered; the command reports the
failure and exits non-zero.

## Firmware upgrades

UniFi OS firmware upgrades can remove `/etc/systemd/system` and may not keep
`/data`. If `/data/easytier` survived, re-extract the package and run:

```sh
sh ./install.sh repair
```

`repair` restores `/etc/systemd/system/easytier.service` from
`/data/easytier/easytier.service`, reloads systemd, and restores boot
enablement if it was previously enabled. It does not start the service. If
`/data/easytier` was lost, restore your configuration backup and run `install`
again.

## Uninstall

```sh
sh ./install.sh uninstall
```

This stops and disables the service, removes the unit and installed binaries,
and keeps `/data/easytier/config.toml` plus any other user files in
`/data/easytier`.
