# EasyTier router releases

As a router administrator I want verified, offline-installable packages for the latest stable EasyTier without building Rust or exposing my network to CI.

## Acceptance criteria

1. Check EasyTier/EasyTier using gh at 03:17 UTC daily (editable cron) and manually.
   Compare numeric versions against published releases here, ignoring drafts and prereleases.
   Start at vX.Y.Z-1, skip unchanged or older versions, and increment the packaging revision only for a manual rebuild.
   Fail on API errors and serialize publishers.
2. Verify upstream ZIP digests and ELF targets, then package only core and cli with license notices and source provenance.
   Publish three Entware IPKs (mipsel-3.4, mips-3.4, aarch64-3.10) and a native ARM64 DEB for compatible UniFi OS Cloud Gateways.
   Build unsigned APKs without compiling for each official Linux CLI ZIP in the selected release, not Android APKs. Document which packages stock Alpine can install.
3. Provide a single example, never active credentials or public peers.
   Use /opt/etc/easytier/config.toml on Entware and /data/easytier/config.toml on UniFi.
   Start only at the administrator's request or on an explicitly enabled boot; check TUN and configuration before starting.
   Preserve state, secrets and enablement on upgrade, validate before restarting only previously running instances and report failures.
   Keep user configuration on removal; UniFi purge removes EasyTier configuration without touching unrelated data.
   Explicit UniFi removal also disarms recovery and deletes the package's cached DEB and boot policy.
   Provide offline recovery of the installed UniFi version and boot policy after a firmware upgrade when the required storage and boot trigger survive.
   Recover only a genuinely missing package, without network access or polling; never automatically roll back an installed package.
   Record recovery failures in the local journal without leaking config or secrets. No external notifications or required controller credentials.
4. Test through public interfaces without QEMU. Use one build job per format (IPK, APK, DEB); require all three before drafting the release. Verify the exact set, package checksums and common upstream provenance; inspect the DEB without installing it or executing package scripts in the publisher.
   Reuse a matching interrupted draft without replacing published assets. Wait at most 60 seconds for a newly created draft to become visible rather than creating a duplicate.
   Keep the daily schedule and manual rebuild. Pin actions and give only the publisher write access. On `main`, publish the complete verified set when a release tag is selected; never publish from a pull request.

## Outside this release

No router access from Actions, firewall or route management, feed, automatic router updates, web UI, or firmware persistence guarantee.
No migration from the old UniFi archive and no native push-notification guarantee.
Source compilation is a separate future milestone.
