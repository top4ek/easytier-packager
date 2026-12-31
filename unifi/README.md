# EasyTier for UniFi OS ARM64

The native `easytier-unifi_<version>_arm64.deb` is an integration candidate, not a published release. It targets Cloud Gateways with an ARM64 UniFi OS host, dpkg, systemd, persistent `/data`, and TUN. It has not been tested on a gateway.

## Install and activate

Copy the verified DEB to the gateway and install it as root. The host must already have systemd installed; `dpkg -i` does not fetch dependencies.

```sh
dpkg -i ./easytier-unifi_<version>_arm64.deb
```

Installation registers `easytier.service` without creating an active config, starting the service, or enabling it at boot. Once `/data` is mounted, initialize a new config only if you do not already have one:

```sh
[ -d /data/easytier ] || install -d -m 0700 /data/easytier
if [ ! -e /data/easytier/config.toml ] && [ ! -L /data/easytier/config.toml ]; then
    install -m 0600 /usr/share/doc/easytier-unifi/config.toml.example /data/easytier/config.toml
fi
vi /data/easytier/config.toml
systemctl enable --now easytier
```

Use `systemctl start`, `stop`, `status`, `restart` and `disable` with `easytier` as usual. `disable` changes boot policy; use `disable --now` to also stop the current instance. The unit orders startup after the mount units for `/data/easytier`, then checks TUN, a readable non-empty config, and `easytier-core --check-config`. Config validation output is suppressed so it cannot expose secrets in the journal.

## Upgrade, reinstall or downgrade

Install the desired local DEB with `dpkg -i`. Config bytes and permissions and systemd boot enablement are unchanged. Only a running instance is restarted, and only after the new binary validates the config and TUN. If config validation fails, the old process is not stopped. Reload and restart failures are reported by dpkg; it does not roll back binaries automatically. Fix the cause and run `dpkg --configure easytier-unifi`, then use `systemctl` to start the service explicitly if it is stopped. To downgrade, install a previous compatible DEB; `v2.7.2-1` was not a DEB.

## Remove or purge

`apt remove easytier-unifi` stops and disables the service and removes the packaged unit, leaving `/data/easytier/config.toml`. `apt purge easytier-unifi` also removes that config, even after a prior removal. Purge does not delete the data directory, other files in it, or shared boot infrastructure. Mount `/data` before purging.

## Firmware upgrades

Keep a copy of the verified DEB and a private copy of the config off-device. This candidate does not cache itself or install a firmware recovery trigger. The offline recovery artifact and persisted boot policy are tracked in #17, and firmware boot integration is tracked in #18. Do not rely on the candidate for unattended recovery or a factory reset.
