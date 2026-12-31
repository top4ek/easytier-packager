# EasyTier on Alpine Linux

The standalone APK installs both `easytier-core` and `easytier-cli`, an OpenRC service template, a configuration example and license/source notices. It is an APKv3 for **Alpine 3.24 on x86_64 or aarch64** with `apk-tools` 3 and OpenRC 0.63.2 or newer. It does not need a glibc shim. The package creates the system user and group `easytier` and sets `/etc/easytier` to `root:easytier` mode `0750`. It does not create an instance, start a process or enable a service at boot.

EasyTier v2.7.2 publishes self-contained Linux x86_64 and aarch64 archives but no 32-bit Linux x86 archive. The upstream `app-*-release.apk` files are Android apps, not Alpine packages. No 32-bit `x86` APK is produced.

## Build

From the repository root in an isolated Alpine builder, use Python 3.11+, `apk-tools` 3 and authenticated `gh`. Run as root inside the builder so the package records root ownership:

```sh
python3 alpine.py v2.7.2-2 --dist dist-alpine
python3 alpine.py v2.7.2-2 --arch aarch64 --dist dist-alpine-aarch64
```

The default architecture is `x86_64`. The build verifies the official release archive against GitHub release metadata and the upstream checksum manifest, records the source commit and rejects executables that target the wrong architecture or require a loader. For an offline build, pass `--upstream DIR` with an independently verified `easytier-linux-<arch>-v2.7.2.zip`, its official `SHA256SUMS`, and `UPSTREAM_COMMIT` containing the verified full commit ID. A local manifest is only as trustworthy as its source. Use a fresh output directory and keep the `apk-tools` version fixed when comparing reproducible builds.

The unsigned build writes only `easytier-<version>-r<revision>-<arch>.apk`, `provenance.txt` and `SHA256SUMS`. The scheduled Entware/UniFi publisher does not consume it.

To download a CI build without publishing a release, run **Alpine APK** from Actions on the repository's `main` branch. Set **revision** to `2` (the default) or a higher integer without leading zeros. Download and extract `easytier-alpine-x86_64` or `easytier-alpine-aarch64` for the target returned by `apk --print-arch`. Each artifact contains the unsigned `2.7.2-r<revision>` APK, `provenance.txt` and `SHA256SUMS`. CI tests a signed copy for a trusted offline upgrade from `2.7.2-r1` on each native architecture. Pull requests test revision `2`; use a trusted `main` run for installation, not an unreviewed PR. The artifacts expire after seven days.

CI builds the same candidate twice and compares the APK, `provenance.txt` and `SHA256SUMS` byte for byte. It checks the exact three regular files, both checksums, and provenance for the requested revision and architecture before uploading the unsigned artifact. To repeat that check offline (Python 3.11+, no `apk` or root required):

```sh
python3 alpine.py v2.7.2-2 --arch aarch64 --dist /path/to/extracted-artifact --verify
```

This checks internal consistency, not authenticity. The native tests sign copies with a temporary key, check trust rejection, and run the complete OpenRC lifecycle without `--allow-untrusted`. After both native jobs pass, CI rehearses preparing and verifying the signed release set with another temporary key. It does not upload those signed copies or create a release.

## Prepare a signed GitHub Release

Use the reviewed checkout at the SHA of a successful **Alpine APK** run on `main`. Download both unsigned artifacts from that one run into `candidates/`, using their artifact names as subdirectories. Keep the signing private key on an offline operator-controlled Alpine 3.24 builder with `python3`, `openssl` and `apk-tools` 3. If this is the first release, the operator provisions and backs up a dedicated key there (`umask 077; openssl genpkey -algorithm RSA -out /secure/easytier-alpine.pem`). Reuse the key for subsequent releases; never upload it, including to GitHub Actions.

```sh
python3 alpine_release.py v2.7.2-2 --candidates candidates \
  --sign-key /secure/easytier-alpine.pem --dist dist-alpine-release
```

The command leaves the unsigned inputs untouched, checks that their source metadata agrees, signs a copy of each APK, verifies both against only the release key, and writes exactly five assets: two signed APKs, `easytier-alpine.pub`, combined `provenance.txt` and `SHA256SUMS`. It prints the exact per-architecture URLs, signed SHA-256 checksums and the SHA-256 fingerprint of the public key's DER bytes. Save that output for the release notes and send the public-key fingerprint to recipients through a separate authenticated channel.

**Only after explicit release approval**, from the GitHub-connected workstation, create a draft at the tested commit:

```sh
gh release create alpine-v2.7.2-r2 dist-alpine-release/* --draft --latest=false \
  --target "$source_sha" --title 'EasyTier 2.7.2-r2 for Alpine' --notes-file release-notes.txt
```

Set `source_sha` to the tested commit and use the preparation output and successful CI run URL in `release-notes.txt`. For a different revision, use the tag printed by the tool. If the tag or a draft already exists, stop and inspect it; never replace a published asset. Before publishing, download the draft assets to a fresh directory, check the exact five names and compare their digests with the local signed set. Mark the release as **not latest**, then publish it from the draft. Re-download by the versioned URL and repeat digest and signature verification after publication.

The `alpine-v…` tag is independent of scheduled `v…` router releases and does not change their expected assets or revision selection. A combined router/Alpine release would require the producer, verifier, publisher and expected artifact set to change together at the [#21 integration gate](https://github.com/top4ek/easytier-packager/issues/21).

## Install a signed release offline

Download the APK matching `apk --print-arch`, `SHA256SUMS` and the public key for the same versioned release. For example, on x86_64, the planned first release asset is `https://github.com/top4ek/easytier-packager/releases/download/alpine-v2.7.2-r2/easytier-2.7.2-r2-x86_64.apk`. Transfer them to the host. Compare the public key fingerprint with the one received from the operator, using `openssl pkey -pubin -in easytier-alpine.pub -outform DER | sha256sum` on a trusted workstation. Do not trust a fingerprint obtained only from the same download.

As root, from the download directory after verifying the fingerprint:

```sh
revision=2
package="easytier-2.7.2-r${revision}-$(apk --print-arch).apk"
sha256sum --check --ignore-missing SHA256SUMS
# Proceed only if the selected APK and the key are both listed as OK.
install -m 0644 easytier-alpine.pub /etc/apk/keys/easytier-alpine.pub &&
  apk --network=no verify "./$package" &&
  apk --network=no add "./$package" &&
  easytier-core --version &&
  easytier-cli --version
```

The standard offline install and upgrade do not use `--allow-untrusted`.

### Unsigned development artifacts

If explicitly testing a trusted unsigned Actions build before release, transfer all three files. Do not use this exception for published releases or artifacts of unknown origin:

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
