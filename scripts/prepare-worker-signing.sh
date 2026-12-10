#!/usr/bin/env bash
# Prepare a builder key and pin its public verification key on the dedicated VM.
set -euo pipefail
multipass exec stratos-node-1 -- bash -se <<'GUEST'
set -euo pipefail
builder() { sudo -n -H -u stratos-builder -- "$@"; }
runtime() { sudo -n -H -u stratos-runtime -- "$@"; }
keydir=/var/lib/stratos-builder/.stratos-signing
public=/etc/stratos/worker-trust/builder.pub
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
builder bash -se -- "$keydir" <<'KEY'
set -euo pipefail
umask 077
dir=$1
exec 9>"$HOME/.stratos-signing.lock"
flock -x 9
if [[ ! -e "$dir" ]]; then
  tmp=$(mktemp -d "$HOME/.signing.XXXXXXXX")
  trap 'rm -rf -- "$tmp"' EXIT
  openssl rand -hex 32 > "$tmp/password"
  export COSIGN_PASSWORD="$(cat "$tmp/password")"
  (cd "$tmp" && cosign generate-key-pair)
  mv -T "$tmp" "$dir"
fi
[[ "$(stat -c %a "$dir")" == 700 ]]
for f in password cosign.key; do
  [[ -f "$dir/$f" && ! -L "$dir/$f" && "$(stat -c %a "$dir/$f")" == 600 ]]
done
KEY
builder cat "$keydir/cosign.pub" > "$work/public"
openssl pkey -pubin -in "$work/public" -noout
sudo -n install -d -m 0755 /etc/stratos/worker-trust
if [[ -e "$public" ]]; then
  cmp "$work/public" "$public"
else
  sudo -n install -m 0644 "$work/public" "$public"
fi
if runtime test -r "$keydir/cosign.key" || runtime test -r "$keydir/password"; then
  echo 'Runtime has access to signing secrets' >&2
  exit 1
fi
openssl rand -hex 32 > "$work/challenge"
builder bash -ec '
  umask 077
  tmp=$(mktemp -d)
  trap '\''rm -rf -- "$tmp"'\'' EXIT
  cat > "$tmp/blob"
  export COSIGN_PASSWORD="$(cat "$1/password")"
  cosign signing-config create --out "$tmp/offline.json" >&2
  cosign sign-blob --yes --signing-config "$tmp/offline.json" --key "$1/cosign.key" --bundle "$tmp/bundle" "$tmp/blob" >&2
  cat "$tmp/bundle"
' sh "$keydir" < "$work/challenge" > "$work/bundle"
# Only the challenge and signature bundle cross the service-account boundary.
chmod 0711 "$work"
chmod 0444 "$work/challenge" "$work/bundle"
runtime cosign verify-blob --key "$public" --bundle "$work/bundle" --insecure-ignore-tlog "$work/challenge"
printf 'changed\n' > "$work/tampered"
chmod 0444 "$work/tampered"
if runtime cosign verify-blob --key "$public" --bundle "$work/bundle" --insecure-ignore-tlog "$work/tampered" >/dev/null 2>&1; then
  echo 'An altered challenge passed verification' >&2
  exit 1
fi
echo 'PASS builder signing, runtime verification and rejection of altered content'
GUEST
