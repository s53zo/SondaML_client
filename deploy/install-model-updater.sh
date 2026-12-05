#!/bin/bash
# First-time installation on a systemd Debian linux/amd64 production API host.
# Run from a trusted root-owned checkout of this client, with the audited
# adapter commit and SHA-256 ID of the API release currently being served.
set -euo pipefail

[[ $# == 2 && $EUID == 0 && $1 =~ ^[0-9a-f]{40}$ && $2 =~ ^[0-9a-f]{64}$ ]] || {
    echo 'Usage (as root): install-model-updater.sh DEPLOYED_ADAPTER_COMMIT ACTIVE_BINARY_SHA256' >&2
    exit 2
}
adapter=$1
release=$2
root=/opt/sondaml-api
units=/etc/systemd/system
src=$(cd "$(dirname "$0")/.." && pwd -P)
tool=go1.27.4
tool_hash=7226736c2339719cda28fbf3a54d71aa63bcefe376e98cef00034268dab24840
mount_unit=$(systemd-escape --path --suffix=mount /run/sondaml-update-work)
unit_files=(sondaml-api-model-update.service sondaml-api-model-update.timer
            sondaml-api-model-recover.service sondaml-api-model-repair.service)

[[ "$(uname -sm)" == 'Linux x86_64' && -d "$root/releases/$release" ]]
[[ "$(readlink -f "$root/current")" == "$root/releases/$release" ]]
[[ "$(sha256sum "$root/current/sondaml-engine" | cut -d' ' -f1)" == "$release" ]]
[[ "$(git -C "$src" rev-parse --verify "$adapter^{commit}")" == "$adapter" ]]
[[ "$(stat -c %u "$src")" == 0 && ! -e "$root/updater" && ! -L "$root/updater" ]]
[[ "$(df --output=avail -k "$root" | tail -1)" -gt 1048576 ]]
for file in "${unit_files[@]}" "$mount_unit" sondaml-api.service.d/model-recovery.conf; do
    if [[ -e "$units/$file" || -L "$units/$file" ]]; then
        echo "Existing updater unit requires operator review: $file" >&2
        exit 1
    fi
done

staging=$(mktemp -d "$root/.updater-setup.XXXXXX")
trap 'rm -rf "$staging"' EXIT
pid=$(systemctl show sondaml-api.service -p MainPID --value)
[[ "$pid" != 0 && "$(readlink -f "/proc/$pid/exe")" == "$root/releases/$release/sondaml-engine" ]]

# The published Go SHA-256 is fixed in this audited installer. Refuse an
# existing toolchain here so an unknown compiler cannot inherit its identity.
[[ ! -e "$root/toolchain" && ! -L "$root/toolchain" && ! -e "$root/toolchains/$tool" ]]
curl -fsSL --proto '=https' --proto-redir '=https' --max-time 180 --max-filesize 70680823 \
    "https://go.dev/dl/$tool.linux-amd64.tar.gz" -o "$staging/compiler.tgz"
[[ "$(stat -c %s "$staging/compiler.tgz")" == 70680823 ]]
echo "$tool_hash  $staging/compiler.tgz" | sha256sum --check
tar -xzf "$staging/compiler.tgz" --no-same-owner -C "$staging"
[[ "$("$staging/go/bin/go" version)" == "go version $tool linux/amd64" ]]

install -d -m 755 "$staging/updater/deploy"
git -C "$src" archive "$adapter" client engine ci tested-model.json |
    tar --no-same-owner -xf - -C "$staging/updater"
for file in api_archive.py archive_weather.py; do
    cmp "$staging/updater/client/$file" "$root/current/client/$file"
done
install -m 644 "$src"/deploy/model_{worker,update}.py "$staging/updater/deploy/"
printf '{"initial_release":"%s","adapter_revision":"%s"}\n' "$release" "$adapter" > "$staging/updater/adapter.json"
chmod -R go-w "$staging/updater"
if getent passwd sondaml-build >/dev/null; then
    echo 'Build account already exists; review its ownership and permissions before provisioning.' >&2
    exit 1
fi
useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin sondaml-build
install -d -m 755 "$root/toolchains" "$units/sondaml-api.service.d"
mv -T "$staging/go" "$root/toolchains/$tool"
ln -s "toolchains/$tool" "$root/toolchain"
mv -T "$staging/updater" "$root/updater"

for file in "${unit_files[@]}"; do install -m 644 "$src/deploy/$file" "$units/$file"; done
install -m 644 "$src/deploy/model-update-work.mount" "$units/$mount_unit"
install -m 644 "$src/deploy/model-recovery.conf" "$units/sondaml-api.service.d/model-recovery.conf"
systemd-analyze verify "$units/sondaml-api-model-update.timer" "$units/sondaml-api-model-update.service" \
    "$units/sondaml-api-model-recover.service" "$units/sondaml-api-model-repair.service" "$units/$mount_unit"
systemctl daemon-reload
systemctl start sondaml-api-model-recover.service
[[ "$(systemctl show sondaml-api.service -p MainPID --value)" == "$pid" ]]
echo 'Prepared the updater. After verifying the isolated rehearsal, enable with:'
echo 'systemctl enable --now sondaml-api-model-update.timer'
