#!/usr/bin/env bash
# Evaluate current Python bases against the staging VM's scan policy and sample.
set -euo pipefail
cd "$(dirname "$0")/.."
guest() { multipass exec stratos-node-1 -- "$@"; }
builder() { guest sudo -n -H -u stratos-builder -- sh -ec 'cd "$HOME"; exec "$@"' sh "$@"; }
runtime() { guest sudo -n -H -u stratos-runtime -- sh -ec 'cd "$HOME"; exec "$@"' sh "$@"; }
uid=$(guest id -u stratos-runtime)
engine() { runtime docker --host "unix:///run/user/$uid/docker.sock" "$@"; }
mkdir -p .stratos-results
evidence=$(mktemp "$PWD/.stratos-results/base-check.XXXXXXXX")
echo "Report: $evidence"
(
tmp=$(runtime mktemp -d)
trap 'runtime rm -rf -- "$tmp"' EXIT
scan_dir=$(builder mktemp -d)
trap 'builder rm -rf -- "$scan_dir"; runtime rm -rf -- "$tmp"' EXIT
builder sh -ec 'umask 077; echo "{}" > "$1/trivy.yaml"' sh "$scan_dir"
runtime sh -ec 'cat > "$1/app.py"; chmod 0444 "$1/app.py"' sh "$tmp" < sample-apps/http/app.py
for tag in docker.io/library/python:3.14-alpine cgr.dev/chainguard/python:latest docker.io/library/python:3.14-slim; do
  echo "Checking $tag"
  if ! digest=$(builder skopeo inspect --format '{{.Digest}}' "docker://$tag"); then continue; fi
  [[ "$digest" =~ ^sha256:[a-f0-9]{64}$ ]] || exit 1
  image="${tag%:*}@$digest"
  if builder sh -ec 'cd "$1"; shift; exec "$@"' sh "$scan_dir" trivy --config "$scan_dir/trivy.yaml" image --platform linux/arm64 --image-src remote --scanners vuln,secret \
       --severity HIGH,CRITICAL --exit-code 42 --format json --output /dev/null "$image"; then
    if engine run --rm --platform linux/arm64 --network none --read-only --cap-drop ALL \
      --security-opt no-new-privileges --memory 96m --pids-limit 64 --user 65532:65532 \
      --mount "type=bind,src=$tmp/app.py,dst=/app/app.py,readonly" --entrypoint python "$image" -I -c '
import json, runpy, threading, urllib.request
app = runpy.run_path("/app/app.py")
with app["HTTPServer"](("127.0.0.1", 0), app["Handler"]) as server:
    server.application = app["Application"]("healthy", "probe", 0, False)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    with urllib.request.urlopen("http://127.0.0.1:%d/ready" % server.server_port, timeout=5) as response:
        assert response.status == 200 and json.load(response)["ready"] is True
'; then
      echo "PASS candidate ARM64 base scanned and served /ready: $image"
      exit 0
    fi
  else
    code=$?
    if [[ "$code" != 42 ]]; then
      echo "Trivy execution failed for $image (exit $code); scan incomplete." >&2
      exit "$code"
    fi
    echo "Candidate rejected by scan policy: $image"
  fi
done
echo 'No candidate passed both checks.' >&2
exit 1
) 2>&1 | tee "$evidence"
