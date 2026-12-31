# EasyTier router packages

This project repackages the official [EasyTier](https://github.com/EasyTier/EasyTier) Linux `easytier-core` and `easytier-cli` binaries without recompiling them.
It does not deploy to routers, configure peers, change firewall rules or publish an opkg feed.

## Install

Download the appropriate file and `SHA256SUMS` from the same [release](https://github.com/top4ek/easytier-packager/releases).
For private repositories, use an authenticated workstation rather than storing a GitHub token on the router.
From a clean download directory on Linux run `sha256sum --check --ignore-missing SHA256SUMS` and confirm your chosen file is listed as `OK` before transferring it.

- **[Keenetic with Entware](entware/README.md):** run `opkg print-architecture` and match `mipsel-3.4`, `mips-3.4` or `aarch64-3.10` exactly. Install the local IPK using `opkg install ./<filename>.ipk`.
- **[UniFi OS ARM64](unifi/README.md):** use the native DEB for compatible Cloud Gateways. Do not treat the archive from `v2.7.2-1` as a DEB or a downgrade target.
- **[Alpine Linux 3.25 with OpenRC](alpine/README.md):** choose the APK for your architecture. These APKs are unsigned; verify the checksum and use `apk add --allow-untrusted` only for your local file.

No package activates a new tunnel on fresh install.
Create a private configuration from the example, replace the network name and secret, configure peers, address and routing policy, then explicitly enable and start the service.
Alpine uses named instance files; see its guide.
Restrict configuration permissions to the administrator and configure forwarding and firewall policy before activation.
No example is a complete gateway or a guarantee of zero external discovery traffic.
Tunnels require kernel TUN support.
Save a backup and retain local access before upgrading a remote gateway.

## Release automation

Edit the cron in [release.yml](.github/workflows/release.yml) to change the daily 03:17 UTC check.
On `main`, the workflow uses GitHub's latest stable upstream release and published package tags, not a local version file.
For example, `v2.7.2` becomes `v2.7.2-1` on first publication and subsequent runs skip it.
Use **Actions > EasyTier packages > Run workflow** on `main` for an immediate check, or select **rebuild** to build the next packaging revision. To add APKs after `v2.7.2-2`, use **rebuild**; the published revision is not modified.
A lower upstream version never triggers a downgrade.

Pull requests build without publishing.
The workflow builds IPK, APK and DEB in three parallel jobs. The publisher runs only on `main` after all three succeed and a new release tag is selected. It publishes the three Entware IPKs, the UniFi DEB, the APKs for all Linux CLI archives found in the selected upstream release, and one shared `provenance.txt` and `SHA256SUMS`.
Only the publication job receives write access. A failed upload leaves an unpublished draft. Rerun the failed job while its seven-day build artifacts are available.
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
Use `--target ipk` or `--target deb` to build one format. To build an APK locally, follow the [Alpine build instructions](alpine/README.md).
The UniFi DEB prepares local offline recovery. Recovery after a firmware update depends on persistent storage and the boot trigger surviving; no gateway firmware was tested.
Use a fresh output directory for each build.
Tests exercise isolated service lifecycles and package contents, not router kernels or CPU emulation.

The packaging code is [MIT licensed](LICENSE).
EasyTier remains [LGPL-3.0](licenses/EasyTier-LICENSE); see the bundled notices and `provenance.txt` for upstream source and release details.
