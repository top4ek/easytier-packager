# EasyTier router releases

As a router administrator I want verified, offline-installable packages for the latest stable EasyTier without building Rust or exposing my network to CI.

## Acceptance criteria

1. Check EasyTier/EasyTier using gh at 03:17 UTC daily (editable cron) and manually.
   Compare numeric versions against published releases here, ignoring drafts and prereleases.
   Start at vX.Y.Z-1, skip unchanged or older versions, and increment the packaging revision only for a manual rebuild.
   Fail on API errors and serialize publishers.
2. Verify upstream ZIP digests and ELF targets, then package only core and cli with license notices and source provenance.
   Publish three Entware IPKs (mipsel-3.4, mips-3.4, aarch64-3.10) and an arm64 UniFi OS UDM SE tar.gz with an offline installer.
3. Provide a single example, never active credentials or public peers.
   Use /opt/etc/easytier/config.toml on Entware and /data/easytier/config.toml on UniFi.
   Require explicit enablement, check TUN and configuration before starting, support start/stop/status/restart and reboot startup.
   Preserve state, secrets and enablement on upgrade, validate before restarting only previously running instances and report failures.
   Keep user data on removal and support restoring systemd registration after firmware upgrades.
4. Test through public interfaces without QEMU, verify the entire set before publishing a draft with SHA256SUMS, and recover interrupted drafts without replacing published assets.
   Pin actions and isolate write permission to publication.

## Outside this release

No router access from Actions, firewall or route management, feed, automatic router updates, web UI, or firmware persistence guarantee.

The published baseline above used upstream ZIPs. For new package builds, #7 replaces those binary inputs with the reviewed EasyTier source commit and locked Cargo dependencies. Package architecture, install paths and release gates are unchanged by this source transition.
