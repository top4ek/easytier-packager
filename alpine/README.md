# EasyTier on Alpine Linux

The standalone APK installs both `easytier-core` and `easytier-cli`, an OpenRC service, a configuration example and license/source notices. It is an APKv3 for **Alpine 3.23 or newer with `apk-tools` 3**, verified on Alpine 3.24 **x86_64**. It does not need a glibc shim. The package does not start or enable a tunnel and does not install an active configuration.

EasyTier v2.7.2 publishes a self-contained Linux x86_64 archive but no 32-bit Linux x86 archive. The upstream `app-*-release.apk` files are Android apps, not Alpine packages. No 32-bit `x86` or `aarch64` APK is produced.

## Build

From the repository root in an isolated Alpine builder, use Python 3.11+, `apk-tools` 3 and authenticated `gh`. Run as root inside the builder so the package records root ownership. For a signed build, mount the release signing keys read-only from outside the checkout:

```sh
python3 alpine.py v2.7.2-1 --dist dist-alpine \
  --sign-key /keys/easytier.rsa --sign-pubkey /keys/easytier.rsa.pub
```

This verifies the official release archive against GitHub release metadata and the upstream checksum manifest, records the source commit and rejects non-x86_64 or loader-dependent executables. For an offline build, pass `--upstream DIR` with an independently verified `easytier-linux-x86_64-v2.7.2.zip`, its official `SHA256SUMS`, and `UPSTREAM_COMMIT` containing the verified full commit ID. A local manifest is only as trustworthy as its source. Use a fresh output directory and keep the `apk-tools` version fixed when comparing reproducible builds.

Signed builds are checked against the supplied public key alone before the output directory is published. Neither key is included in the output.

For local development without a key, omit both options: `python3 alpine.py v2.7.2-1 --dist dist-alpine`. An unsigned APK is not for distribution. Install it with `apk add --network=no --allow-untrusted ./easytier-2.7.2-r1-x86_64.apk` only if you built it yourself or verified it independently.

Before the first signed release, the operator can create a dedicated RSA key pair. Run this in restricted storage outside the checkout:

```sh
umask 077
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out easytier.rsa
openssl pkey -in easytier.rsa -pubout -out easytier.rsa.pub
```

Keep the private key out of Git, CI artifacts and releases. Distribute only the public key and communicate its SHA-256 file fingerprint through a separately authenticated channel.

This build writes only `easytier-<version>-r<revision>-x86_64.apk`, `provenance.txt` and `SHA256SUMS`. The scheduled Entware/UniFi publisher does not consume it. To publish Alpine alongside those packages, coordinate with [the release integration gate](https://github.com/top4ek/easytier-packager/issues/21): change the producer, verifier's exact expected set, publisher and download docs together, and add offline APK lifecycle verification to that gate.

## Install offline and activate explicitly

Obtain the release public key and check `sha256sum easytier.rsa.pub` against the independently authenticated fingerprint **before** trusting it. Install that public key once, then verify the signed APK and install it. Run these commands as root, from the output directory:

```sh
sha256sum -c SHA256SUMS
install -m 0644 easytier.rsa.pub /etc/apk/keys/easytier.rsa.pub
apk verify ./easytier-2.7.2-r1-x86_64.apk
apk add --network=no ./easytier-2.7.2-r1-x86_64.apk
easytier-core --version
easytier-cli --version
```

The binaries are in `/usr/bin`, the OpenRC service is `/etc/init.d/easytier`, and the license files and embedded `provenance.txt` are in `/usr/share/licenses/easytier`.

For a tunnel, the host must already have OpenRC and kernel TUN support (`/dev/net/tun`). Copy the example once and keep the active file private:

```sh
install -m 0600 /etc/easytier/config.toml.example /etc/easytier/config.toml
```

Edit the copy to replace the placeholders and configure only trusted peers and the desired routing/firewall policy. Then run `rc-service easytier start`; use `rc-update add easytier default` only if you also want startup at boot. Check status with `rc-service easytier status`. The service checks the configuration before starting.

## Upgrade or remove

If running, stop EasyTier with `rc-service easytier stop`. Upgrade by verifying the new APK and repeating `apk add` with the newer file. Start it again only when ready; the administrator's `config.toml` and runlevel choice remain unchanged.

Before removing the APK, stop the service and, if enabled, run `rc-update del easytier default`. Then run `apk del --network=no easytier`. The private configuration is not owned by the package and remains on disk; back it up or remove it separately.
