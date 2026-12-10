#!/bin/sh
set -eu
umask 077
for dir in /run/owner /run/app; do
  if [ ! -s "$dir/password" ]; then
    # The service's volume mounts control which process can read each file.
    od -An -N32 -tx1 /dev/urandom | tr -d ' \n' > "$dir/password.new"
    test "$(wc -c < "$dir/password.new")" -eq 64
    chmod 0444 "$dir/password.new"
    mv "$dir/password.new" "$dir/password"
  fi
done
