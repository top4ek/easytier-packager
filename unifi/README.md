# EasyTier for UniFi OS ARM64

The native `easytier-unifi_<version>_arm64.deb` is an integration candidate, not a published release. It targets compatible Cloud Gateways with an ARM64 UniFi OS host, dpkg, systemd, Python 3, persistent `/data`, and TUN. It has not been tested on a gateway.

## Install and activate

Download the DEB and `SHA256SUMS` from the same verified release or integration artifact. The upstream EasyTier binaries are repackaged, not recompiled; `provenance.txt` identifies the official upstream source and inputs. Verify the file on your workstation before transferring it:

```sh
sha256sum --check --ignore-missing SHA256SUMS
```

Confirm that the chosen DEB is listed as `OK`. On the gateway, install as root with persistent `/data` available. The host must already have systemd and Python 3; `dpkg -i` does not fetch dependencies.

```sh
dpkg -i ./easytier-unifi_<version>_arm64.deb
```

`apt install ./easytier-unifi_<version>_arm64.deb` is also supported on an offline host with dependencies already installed. No migration from the `v2.7.2-1` archive is provided.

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

Keep a verified DEB and a private copy of the config off-device. Install with persistent `/data` available. A successful install, upgrade or downgrade reconstructs the installed version under `/data/easytier/recovery/`, with a separate SHA-256 checksum. The reconstructed DEB contains the same package metadata, scripts and payload, not the live config; its outer bytes need not match the input file. A failed refresh leaves the previous complete generation in place.

Inspect the cached copy as root:

```sh
cd /data/easytier/recovery/current
sha256sum --check --strict SHA256SUMS
dpkg-deb --field package.deb Package Version Architecture
```

On a running systemd host, installation bind-mounts the package's private boot-policy directory from `/data` so plain `systemctl enable` and `disable` update persistent state. `systemctl stop` does not change it. Explicit removal clears both the recovery cache and boot policy.

The one-shot `easytier-unifi-recover.service` runs after storage and the UniFi application restore job, when present. It leaves an already configured package alone and restores a genuinely missing package from its verified local copy. Only a service previously enabled at boot is started. It does not poll, retry indefinitely, or download anything.

This depends on `/data`, the regular boot trigger and its enablement link under `/etc/systemd/system`, and its helper under `/etc/easytier-unifi` surviving the firmware update. Debian simulation does not establish that any particular UniFi OS firmware preserves those files. If the trigger or storage is lost, recovery may not run at all. No factory-reset recovery is promised.

### Recovery diagnostics

```sh
journalctl -b -u easytier-unifi-recover.service --no-pager
systemctl status easytier.service
```

Recovery failures are reported locally, without configuration contents. No push notification is promised. [Alarm Manager](https://help.ui.com/hc/en-us/articles/27721287753239-UniFi-Alarm-Manager-Customize-Alerts-Integrations-and-Automations-Across-UniFi) can send notifications for supported app events; [SIEM integration](https://help.ui.com/hc/en-us/articles/33349041044119-UniFi-System-Logs-SIEM-Integration) exports UniFi logs. Neither documents forwarding arbitrary third-party journal entries into Network alarms. The public Network API references for [10.1.84](https://developer.ui.com/network/v10.1.84/llms.txt) and [11.1.69](https://developer.ui.com/network/v11.1.69/gettingstarted) expose no such input. The [Protect alarm webhook](https://developer.ui.com/protect/v7.1.87/post-v1alarm-managerwebhookid) is Protect-specific and requires an API key and a configured alarm; EasyTier does not depend on Protect or controller credentials.

If dpkg is busy, wait for the other transaction rather than removing any lock file. If the backup or trigger is missing or damaged, mount persistent storage and reinstall from the off-device verified DEB. If the package is installed but the service did not start, check `/dev/net/tun` and the private config before explicitly starting EasyTier; do not copy the config or secrets into support logs.

### UDM SE acceptance checklist

Only run this on a gateway with explicit operator approval, a maintenance window, local console access, and an off-device config backup and verified DEB:

1. Note the UniFi OS and package versions. With dependencies already present and Internet access unavailable to the test, install the DEB. Confirm the cache checksum and that EasyTier did not start or enable itself.
2. With a private test configuration, explicitly enable EasyTier. Upgrade to a verified newer compatible DEB and check that the cached version, config permissions and boot policy still match.
3. Perform an operator-approved firmware update. Check that the trigger and storage survived, the exact version is installed, and that an enabled service starts. For a separate disabled trial, confirm the package recovers without starting EasyTier. If the trigger disappears, stop and use the off-device DEB.
4. Remove the package, reboot, and verify it was not reinstalled and the config still exists. Purge explicitly only if you intend to delete that config.
