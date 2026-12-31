# EasyTier on Alpine Linux

The standalone APK installs both `easytier-core` and `easytier-cli`, an OpenRC service template, a configuration example and license/source notices. It is an unsigned APKv3 for **Alpine 3.24 on x86_64 or aarch64** with `apk-tools` 3 and OpenRC 0.63.2 or newer. It does not need a glibc shim. The package creates the system user and group `easytier` and sets `/etc/easytier` to `root:easytier` mode `0750`. It does not create an instance, start a process or enable a service at boot.

EasyTier v2.7.2 publishes self-contained Linux x86_64 and aarch64 archives but no 32-bit Linux x86 archive. The upstream `app-*-release.apk` files are Android apps, not Alpine packages. No 32-bit `x86` APK is produced.

## Build

From the repository root in an isolated Alpine builder, use Python 3.11+, `apk-tools` 3 and authenticated `gh`. Run as root inside the builder so the package records root ownership:

```sh
python3 alpine.py v2.7.2-2 --dist dist-alpine
python3 alpine.py v2.7.2-2 --arch aarch64 --dist dist-alpine-aarch64
```

The default architecture is `x86_64`. The build verifies the official release archive against GitHub release metadata and the upstream checksum manifest, records the source commit and rejects executables that target the wrong architecture or require a loader. For an offline build, pass `--upstream DIR` with an independently verified `easytier-linux-<arch>-v2.7.2.zip`, its official `SHA256SUMS`, and `UPSTREAM_COMMIT` containing the verified full commit ID. A local manifest is only as trustworthy as its source. Use a fresh output directory and keep the `apk-tools` version fixed when comparing reproducible builds.

This build writes only `easytier-<version>-r<revision>-<arch>.apk`, `provenance.txt` and `SHA256SUMS`. The scheduled Entware/UniFi publisher does not consume it. To publish Alpine alongside those packages, coordinate with [the release integration gate](https://github.com/top4ek/easytier-packager/issues/21): change the producer, verifier's exact expected set, publisher and download docs together, and add offline APK lifecycle verification to that gate.

To download a CI build without publishing a release, run **Alpine APK** from Actions on the repository's `main` branch. Set **revision** to `2` (the default) or a higher integer without leading zeros. Download and extract `easytier-alpine-x86_64` or `easytier-alpine-aarch64` for the target returned by `apk --print-arch`. Each artifact contains the exact `2.7.2-r<revision>` APK tested as an offline upgrade from `2.7.2-r1` on its native architecture, plus `provenance.txt` and `SHA256SUMS`. Pull requests test revision `2`; use a trusted `main` run for installation, not an unreviewed PR. The artifacts expire after seven days.

Before upgrading and uploading, CI builds the same candidate twice from the verified official inputs and compares the APK, `provenance.txt` and `SHA256SUMS` byte for byte on each architecture.

Before testing the trusted install and upload, CI also checks the exact three regular files and requires `SHA256SUMS` to cover both the requested APK and `provenance.txt`. To repeat this check offline after downloading an artifact, run from a trusted checkout (Python 3.11+, no `apk` or root required):

```sh
python3 alpine.py v2.7.2-2 --arch aarch64 --dist /path/to/extracted-artifact --verify
```

Set the tag and architecture to the candidate you requested. This checks file names and checksums, not the authenticity of the APK.

CI also signs a copy in a separate offline Alpine container using a temporary key. It checks that installation fails before the public key is trusted and succeeds afterwards without `--allow-untrusted`. Neither key nor the signed copy leaves that container; the downloadable APK is still unsigned.

## Install offline and activate explicitly

No signing key is needed for manual installation. Transfer all three output files from a build you trust. A checksum detects corruption, but does not authenticate a download: never use `--allow-untrusted` for an APK from an unverified source. Run these commands as root, from the output directory:

```sh
revision=2  # Set this to the revision of the APK you downloaded.
sha256sum -c SHA256SUMS &&
  apk add --network=no --allow-untrusted "./easytier-2.7.2-r${revision}-$(apk --print-arch).apk" &&
  easytier-core --version &&
  easytier-cli --version
```

The binaries are in `/usr/bin`, the OpenRC template is `/etc/init.d/easytier`, and the license files and embedded `provenance.txt` are in `/usr/share/licenses/easytier`. For offline installation, have the system dependencies `busybox`, `openrc` and `python3` installed beforehand. The launcher uses Python's TOML parser to pass `rpc_portal` to EasyTier 2.7.2, which only reads that setting as a process option.

### Configure an instance

Create one private TOML file and one relative service symlink per instance. OpenRC refuses to start unless the TOML is a regular file (not a symlink) owned by `root:easytier` with mode `0640`. Use an ASCII letter or digit first, followed by ASCII letters, digits, underscores or hyphens. As root, for an instance named `office`:

```sh
install -o root -g easytier -m 0640 /etc/easytier/config.toml.example /etc/easytier/office.toml
# Edit office.toml before starting the service; use unique listeners and a loopback RPC address.
ln -s easytier /etc/init.d/easytier.office
rc-service easytier.office start
rc-service easytier.office status
easytier-cli -p 127.0.0.1:15888 node info  # Use this instance's configured RPC address.
rc-update add easytier.office default      # Optional: enable at boot.
```

Set peers, credentials, listeners, RPC and TUN behavior in the instance TOML. `easytier` itself is not a startable service and there is no fallback to `config.toml`. OpenRC waits for its `net` dependency and validates the TOML as the unprivileged user before launch. The validation failure message identifies the file without printing its contents. Core stdout/stderr are not sent to service logs because upstream may print configuration values; use the instance's local RPC for diagnostics. OpenRC supervises each instance separately, with bounded retries.

The host must permit OpenRC to grant `CAP_NET_ADMIN` (TUN and routes) and `CAP_NET_RAW` (FakeTCP) to the service process. No file capabilities are set on the binaries. A tunnel needs kernel TUN support and access to `/dev/net/tun`; a beacon with `[flags]` and `no_tun = true` can start without the device. The package does not change firewall, NAT or global sysctls.

## Upgrade or remove

Before upgrading from the old single-service layout, stop and disable `easytier` with the old package still installed. After installing the new APK, copy the old `config.toml` to a named file with owner `root:easytier` and mode `0640`, then create and explicitly enable the named service if desired. The package does not migrate files or runlevel entries automatically.

For later upgrades, stop running instances, verify the new APK, and repeat `apk add` with the newer file. Instance configurations, service symlinks and runlevel entries are preserved. Start the instances again when ready.

Before removal, stop and disable each instance, and remove its symlink from `/etc/init.d`. Then run `apk del --network=no easytier`. Instance configurations and the system user/group remain, so the permissions also survive a reinstall. Back up or remove them separately.
