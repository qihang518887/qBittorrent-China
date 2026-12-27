#!/usr/bin/env bash
set -euo pipefail

# Only the loopback interface is brought up. The test driver verifies isolation and UID before launching nox.
binary=$(realpath -e "$1")
shift
host_net=$(stat -Lc %i /proc/self/ns/net)
cd qbt-punch
for mode in "$@"; do
    sudo unshare --net -- bash -eu -c '
        ip link set lo up
        exec setpriv --reuid="$1" --regid="$2" --clear-groups --no-new-privs \
            env -i PATH=/usr/bin:/bin GITHUB_ACTIONS=true LD_LIBRARY_PATH="$3" \
            /usr/bin/python3 -B -m tests.isolated_client "$4" "$5" "$6"
    ' bash "$(id -u)" "$(id -g)" "${LD_LIBRARY_PATH:-}" "$binary" "$host_net" "$mode"
done
