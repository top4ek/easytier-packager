# EasyTier on Alpine Linux

The unsigned APKv3 installs `easytier-core`, `easytier-cli`, an OpenRC service template, a configuration example and license/source notices. It requires `apk-tools` 3 and OpenRC 0.63.2 or newer. It does not need a glibc shim. Installation creates the system user and group `easytier` and sets `/etc/easytier` to `root:easytier` mode `0750`, but does not start or enable a service.

On Alpine 3.25 use the file matching `apk --print-arch`, except **`armv7` uses the `armv7hf` filename**. For v2.7.2 the stock Alpine targets are `x86_64`, `aarch64`, `armhf`, `armv7`, `loongarch64`, `ppc64le`, and `riscv64`. The additional `arm` and `armv7` files contain upstream's static soft-float alternatives; their APK metadata uses `armhf` and `armv7` respectively. The `mips` and `mipsel` files are for compatible custom APK-based systems; stock Alpine 3.25 has no such ports. Upstream's `app-*-release.apk` files are for Android and are not inputs.

## Build

From the repository root in an isolated Alpine 3.25 builder, use Python 3.11+, `apk-tools` 3 and authenticated `gh`. Run as root inside the builder so the package records root ownership:

```sh
python3 alpine.py v2.7.2-2 --dist dist-alpine
python3 alpine.py v2.7.2-2 --arch aarch64 --dist dist-alpine-aarch64
```

By default this builds `x86_64`; pass multiple upstream suffixes after `--arch` to build them together. The build verifies the official archives against upstream checksums and GitHub release metadata, records the source commit, and rejects binaries with the wrong ELF architecture or a dynamic loader. To build offline, pass `--upstream DIR` containing the verified ZIPs, the upstream `SHA256SUMS`, and `UPSTREAM_COMMIT` with the full verified commit ID.

Use a fresh output directory and keep the `apk-tools` version fixed for reproducibility. To verify the exact files, checksums and provenance of a build directory offline, repeat the command with the same `--arch` and `--dist`, replacing `--upstream` with `--verify`.

The **EasyTier packages** workflow builds the APKs for every Linux CLI ZIP in the selected upstream release in one builder, without compiling or executing foreign binaries. An unrecognized upstream architecture blocks publication instead of silently omitting it. CI exercises offline install, upgrade, OpenRC and removal on x86_64. Packages for other architectures are checked as archives, not run on target hardware. APKs are published in the same `v…` release as the IPKs and DEB after all formats pass.

## Install an unsigned APK offline

Download the APK for your architecture and `SHA256SUMS` from the same reviewed release. A matching checksum detects corruption; it does not authenticate the publisher. Do not install an APK of unknown origin.

As root, from the download directory:

```sh
version=2.7.2-r3  # Use the package version you downloaded.
arch=$(apk --print-arch)
[ "$arch" != armv7 ] || arch=armv7hf
package="easytier-${version}-${arch}.apk"
digest=$(awk -v file="$package" '$2 == file { digest = $1; matches++ }
    END { if (matches != 1) exit 1; print digest }' SHA256SUMS) &&
  printf '%s  %s\n' "$digest" "$package" | sha256sum -c - &&
  apk add --network=no --allow-untrusted "./$package" &&
  easytier-core --version &&
  easytier-cli --version
```

Use `--allow-untrusted` only for this verified local file. Do not change the host's APK trust settings.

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

For later upgrades, stop running instances and repeat the offline install command with the new file and its matching checksum. Instance configurations, service symlinks and runlevel entries are preserved. Start the instances again when ready.

Before removal, stop and disable each instance, and remove its symlink from `/etc/init.d`. Then run `apk del --network=no easytier`. Instance configurations and the system user/group remain, so the permissions also survive a reinstall. Back up or remove them separately.
