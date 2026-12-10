#!/usr/bin/env bash
# Sign and verify the pinned ARM64 sample base in the VM's private registry.
set -euo pipefail
cd "$(dirname "$0")/.."
base=$(awk '$1=="FROM" {print $2;exit}' sample-apps/http/Dockerfile)
[[ "$base" =~ ^cgr\.dev/chainguard/python@sha256:[a-f0-9]{64}$ ]]
multipass exec stratos-node-1 -- bash -se -- "$base" <<'GUEST'
set -euo pipefail
state="$HOME/.stratos-registry"
registry=127.0.0.1:5443
repo="$registry/stratos/signing-check"
sudo -n apt-get install --no-remove -y skopeo
prepare_login() {
  local user=$1 role=$2
  local home
  home=$(getent passwd "$user" | cut -d: -f6)
  [[ "$home" == "/var/lib/$user" ]]
  sudo -n -H -u "$user" mkdir -m 700 -p "$home/.stratos-registry"
  sudo -n -H -u "$user" sh -ec 'umask 077; cat > "$HOME/.stratos-registry/ca.crt"' < "$state/ca.crt"
  sudo -n -H -u "$user" skopeo login --authfile "$home/.stratos-registry/config.json" \
    --cert-dir "$home/.stratos-registry" --username "$role" --password-stdin "$registry" < "$state/$role.password"
}
prepare_login stratos-builder builder
prepare_login stratos-runtime executor
as_worker() {
  local user=$1 cfg="/var/lib/$1/.stratos-registry"
  shift
  sudo -n -H -u "$user" env DOCKER_CONFIG="$cfg" SSL_CERT_FILE="$cfg/ca.crt" "$@"
}
# The runtime probe already pulled the pinned base. Use its daemon to export the
# local ARM64 image, then let the builder publish with its own registry login.
uid=$(id -u stratos-runtime)
runtime_docker() {
  as_worker stratos-runtime docker --host "unix:///run/user/$uid/docker.sock" "$@"
}
runtime_docker image inspect "$1" --format '{{.Architecture}}' | grep -qx arm64
work=$(as_worker stratos-builder mktemp -d)
cleanup() { as_worker stratos-builder rm -rf -- "$work"; }
trap cleanup EXIT
runtime_docker save "$1" | as_worker stratos-builder sh -ec 'umask 077; cat > "$1/base.tar"' sh "$work"
as_worker stratos-builder bash -se -- "$work" "$repo" <<'SIGN'
set -euo pipefail
cd "$1"
skopeo copy --authfile "$DOCKER_CONFIG/config.json" --dest-cert-dir "$DOCKER_CONFIG" \
  --digestfile digest "docker-archive:base.tar" "docker://$2:arm64-probe"
digest=$(cat digest)
[[ "$digest" =~ ^sha256:[a-f0-9]{64}$ ]]
cosign signing-config create --out offline.json
export COSIGN_PASSWORD="$(cat "$HOME/.stratos-signing/password")"
cosign sign --yes --signing-config offline.json --key "$HOME/.stratos-signing/cosign.key" "$2@$digest"
SIGN
digest=$(as_worker stratos-builder cat "$work/digest")
as_worker stratos-runtime cosign verify --key /etc/stratos/worker-trust/builder.pub \
  --insecure-ignore-tlog=true "$repo@$digest" >/dev/null
echo "PASS runtime verified builder signature for private OCI image $repo@$digest"
GUEST
