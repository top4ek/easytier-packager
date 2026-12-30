# EasyTier on Entware

Installed layout:

- `/opt/bin/easytier-core`, `/opt/bin/easytier-cli`: injected by the package builder.
- `/opt/etc/easytier/config.toml.example`: example only; no live config is shipped.
- `/opt/etc/easytier/config.toml`: your configuration (preserved on upgrade/removal).
- `/opt/etc/init.d/S99easytier`: service script, also sourced by `rc.unslung`.
- `/opt/etc/easytier/enabled`: explicit enablement marker (preserved on upgrade/removal).
- `/opt/var/run/easytier.pid`, `/opt/var/log/easytier.log`: runtime files.

## Configure and enable

```sh
cp /opt/etc/easytier/config.toml.example /opt/etc/easytier/config.toml
vi /opt/etc/easytier/config.toml        # set your own secret and private peers
/opt/etc/init.d/S99easytier enable      # explicit opt-in, required before start
/opt/etc/init.d/S99easytier start
```

`start`, `restart` and post-upgrade restart validate the core binary, run
`easytier-core --check-config -c "$ET_CONFIG"` with output suppressed,
require `/opt/etc/easytier/config.toml` to be a non-empty readable regular
file, and check `/dev/net/tun` is a read/write character device. Load the
`tun` kernel module first if it is missing. The config directory is kept at
mode 0700, while config, log, pid, and enablement files are mode 0600.

## Operations

```sh
/opt/etc/init.d/S99easytier status      # exit 0 running, 3 stopped
/opt/etc/init.d/S99easytier stop
/opt/etc/init.d/S99easytier restart
/opt/etc/init.d/S99easytier disable     # stop and remove explicit enablement
```

Once enabled, `rc.unslung start` starts EasyTier at boot. The init script is
safe to source (it never calls `exit`). PID files are trusted only when the
recorded pid is alive and `/proc/<pid>/cmdline` contains the exact
`easytier-core` path; stale or foreign PIDs are never signaled.

## Upgrade and removal

- Upgrade while running: `prerm upgrade` stops the service and records that it
  was running; `postinst configure` validates the new core/config/TUN and
  restarts only that previously running instance, reporting failure non-zero.
- Upgrade of a stopped service or fresh install never starts it.
- `/opt/etc/easytier/config.toml`, secrets and the enablement marker are never
  overwritten or deleted; user data is kept on package removal.

For sandboxed tests, override `EASYTIER_ROOT` (prefix for `/opt`),
`EASYTIER_TUN` (default `/dev/net/tun`), `EASYTIER_STOP_TIMEOUT`,
and `EASYTIER_STOP_POLL`.
