# EasyTier router packages

This project repackages the official [EasyTier](https://github.com/EasyTier/EasyTier) Linux `easytier-core` and `easytier-cli` binaries without recompiling them.
It does not deploy to routers, configure peers, change firewall rules or publish an opkg feed.

## Install

Download the appropriate file and `SHA256SUMS` from the same [release](https://github.com/top4ek/easytier-packager/releases).
For private repositories, use an authenticated workstation rather than storing a GitHub token on the router.
From a clean download directory on Linux run `sha256sum --check --ignore-missing SHA256SUMS` and confirm your chosen file is listed as `OK` before transferring it.

- **[Keenetic with Entware](entware/README.md):** run `opkg print-architecture` and match `mipsel-3.4`, `mips-3.4` or `aarch64-3.10` exactly. Install the local IPK using `opkg install ./<filename>.ipk`.
- **[Published UniFi archive (`v2.7.2-1`)](unifi/README.md):** on supported UniFi OS, extract the arm64 `.tar.gz` into an empty directory and run `sh ./install.sh install` there as root. Keep the archive for offline recovery.

Neither installer activates a new tunnel.
Create a private `config.toml` from the example, replace the network name and secret, configure peers, address and routing policy, then explicitly enable and start the service.
Restrict configuration permissions to the administrator and configure forwarding and firewall policy before activation.
No example is a complete gateway or a guarantee of zero external discovery traffic.
Both targets require TUN support in the firmware.
Save a backup and retain local access before upgrading a remote gateway.
UniFi firmware upgrades may require `sh ./install.sh repair` or reinstallation.

For Alpine Linux 3.25 with OpenRC (x86_64 or aarch64), see the [Alpine APK release and offline installation guide](alpine/README.md).
Alpine APKs use a separate, operator-approved release and are not part of the scheduled router release download set.

## Release automation

Edit the cron in [release.yml](.github/workflows/release.yml) to change the daily 03:17 UTC check.
On `main`, the workflow uses GitHub's latest stable upstream release and published package tags, not a local version file.
For example, `v2.7.2` becomes `v2.7.2-1` on first publication and subsequent runs skip it.
Use **Actions > Router packages > Run workflow** on `main` for an immediate check, or select **rebuild** to build the next packaging revision.
A lower upstream version never triggers a downgrade.

Pull requests build without publishing.
Router releases are paused while the native UniFi DEB is under integration. Leave `UNIFI_DEB_RELEASES_ENABLED` unset until the lifecycle and offline recovery are ready and the integration checks in #21 pass. Alpine releases are unaffected.
Only the publication job receives write access.
A failed upload leaves an unpublished draft that the next attempt can resume.
A draft marked as a prerelease is not resumed by the stable publisher; if it blocks the intended tag, inspect it in GitHub before retrying.
Before uploading, the workflow rejects missing or unexpected entries and damaged archives inside the Entware IPKs and UniFi DEB, even if the package checksums match.
The workflow checks uploaded SHA-256 digests before publishing the complete set.
Checksums detect corruption, not compromise of the upstream account.

## Local verification

Use Linux, Python 3.11+, `dpkg-deb`, `ar` and authenticated GitHub CLI (`gh`).

```sh
python3 -m unittest discover -s tests
python3 versions.py
python3 build.py v2.7.2-2
(cd dist && sha256sum -c SHA256SUMS)
```

The build writes three Entware IPKs, one candidate `easytier-unifi_<version>_arm64.deb`, `provenance.txt` and `SHA256SUMS` into `dist/`.
The candidate does not provision offline recovery and is not ready to replace the published UniFi archive on a gateway.
Use a fresh output directory for each build.
Tests exercise isolated service lifecycles and package contents, not router kernels or CPU emulation.

The packaging code is [MIT licensed](LICENSE).
EasyTier remains [LGPL-3.0](licenses/EasyTier-LICENSE); see the bundled notices and `provenance.txt` for upstream source and release details.
