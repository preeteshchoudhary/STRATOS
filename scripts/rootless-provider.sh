#!/usr/bin/env bash
# This script runs as ubuntu and uses guest sudo only for package management.
set -euo pipefail
export LC_ALL=C
[[ "$(dpkg --print-architecture)" == arm64 ]]
if [[ "$(dpkg-query -W -f='${db:Status-Status}' docker-ce 2>/dev/null || :)" != installed ]]; then
  dpkg-query -W -f='${db:Status-Status}\n' docker.io | grep -qx installed
  sudo -n apt-get install --no-remove -y rootlesskit
  for name in dockerd-rootless.sh dockerd-rootless-setuptool.sh; do
    if ! command -v "$name" >/dev/null; then
      src="/usr/share/docker.io/contrib/$name"
      dpkg-query -S "$src" | grep -q '^docker.io:'
      sudo -n install -m 0755 "$src" "/usr/local/bin/$name"
    fi
  done
else
  version=$(dpkg-query -W -f='${Version}' docker-ce)
  target="docker-ce-rootless-extras=$version"
  installed=$(dpkg-query -W -f='${db:Status-Status} ${Version}' docker-ce-rootless-extras 2>/dev/null || :)
  if [[ "$installed" != "installed $version" ]]; then
    work=$(mktemp -d)
    hookdir=$(sudo -n mktemp -d)
    trap 'rm -rf -- "$work"; sudo -n rm -rf -- "$hookdir"' EXIT
    cd "$work"
    apt-cache policy docker-ce docker-ce-rootless-extras rootlesskit
    apt-cache rdepends --installed rootlesskit
    apt-get -s install "$target" | tee plan
    awk '/^(Inst|Remv|Conf|Purg) / {
      if (!(($1 == "Remv" && $2 == "rootlesskit") ||
            (($1 == "Inst" || $1 == "Conf") && $2 == "docker-ce-rootless-extras"))) {
        print "Unexpected APT action: " $0 > "/dev/stderr"; exit 1
      }
    }' plan
    apt-get download "$target"
    debs=(./*.deb)
    [[ ${#debs[@]} == 1 ]]
    deb=${debs[0]}
    [[ "$(dpkg-deb -f "$deb" Package)" == docker-ce-rootless-extras &&
       "$(dpkg-deb -f "$deb" Version)" == "$version" &&
       "$(dpkg-deb -f "$deb" Architecture)" == arm64 ]]
    dpkg-deb -c "$deb" > files
    for name in rootlesskit dockerd-rootless.sh dockerd-rootless-setuptool.sh; do
      awk -v p="./usr/bin/$name" '$1 ~ /^-..x/ && $NF == p {found=1} END {exit !found}' files
    done
    # Check the solver's actual dpkg actions under the APT transaction lock.
    cat > guard <<'GUARD'
#!/usr/bin/awk -f
NR == 1 { if ($0 != "VERSION 2") exit 1; next }
!actions && /^$/ { actions=1; next }
actions {
  if (NF != 5) exit 1
  if ($1 == "rootlesskit" && $4 == "-" && $5 == "**REMOVE**") next
  if ($1 == "docker-ce-rootless-extras" && ($5 == "**CONFIGURE**" || $5 ~ /\.deb$/)) next
  print "Rejected APT action for " $1 > "/dev/stderr"; exit 1
}
END { if (!actions) exit 1 }
GUARD
    hook="$hookdir/guard"
    sudo -n install -m 0755 guard "$hook"
    sudo -n apt-get -y -o "DPkg::Pre-Install-Pkgs::=$hook" -o "DPkg::Tools::Options::$hook::Version=2" install "$target"
  fi
  for name in rootlesskit dockerd-rootless.sh dockerd-rootless-setuptool.sh; do
    path=$(command -v "$name")
    dpkg-query -S "$path" | grep -q '^docker-ce-rootless-extras:'
  done
fi
rootlesskit --version
sh -n "$(command -v dockerd-rootless-setuptool.sh)"
echo "PASS rootless provider and setup scripts"
