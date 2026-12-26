#!/bin/bash
# One booted iOS simulator at a time across all omp sessions.
# Linked as ~/.local/bin/xcrun and ~/.local/bin/xcodebuild, ahead of /usr/bin.
# Outside omp, and for anything that cannot boot a simulator, it runs the real tool untouched.
# The booted-device list is the slot; the lock only makes "check, then boot" atomic.
# ponytail: calls to /usr/bin/xcrun, Simulator.app and an already hashed path skip the gate.
real="${SIM_GATE_BIN:-/usr/bin}"
tool="$(basename "$0")"
lock="${SIM_GATE_LOCK:-$HOME/.cache/sim-gate.lock}"
wait_s="${SIM_GATE_WAIT:-240}" # below omp's 300s bash deadline, so the message is seen

[ -n "${OMPCODE:-}" ] || exec "$real/$tool" "$@"

target="" mode=""
if [ "$tool" = xcrun ] && [ "${1:-}" = simctl ]; then
  case "${2:-}" in
    boot) mode=boot target="${3:-}" ;;
    bootstatus) case " $* " in *" -b "* | *" -bd "* | *" -bc "* | *" -bcd "*) mode=boot target="${3:-}" ;; esac ;;
  esac
else
  if [ "$tool" = xcrun ] && [ "${1:-}" = xcodebuild ]; then tool=xcodebuild; shift; fi
  if [ "$tool" = xcodebuild ]; then
    testing="" dests=0 args=() skip=""
    for a in "$@"; do
      if [ -n "$skip" ]; then skip=""; continue; fi
      case "$a" in
        test | test-without-building) testing=1 ;;
        *"platform=iOS Simulator"*)
          dests=$((dests + 1))
          target="$(sed -nE 's/.*(^|,)id=([^,]+).*/\2/p' <<<"$a")" ;;
        -parallel-testing-enabled) skip=1; continue ;;
      esac
      args+=("$a")
    done
    if [ -n "$testing" ] && [ "$dests" -gt 0 ]; then
      mode=test
      # Parallel testing boots hidden simulator clones.
      set -- -parallel-testing-enabled NO "${args[@]}"
      if [ "$dests" -gt 1 ]; then
        echo "sim-gate: only one simulator may run at a time; test one -destination per run" >&2
        exit 64
      fi
    fi
  fi
fi
[ -n "$mode" ] || exec "$real/$tool" "$@"

live() { # udid<TAB>name of every simulator that is not fully shut down
  "$real/xcrun" simctl list devices -j |
    jq -r '.devices[][] | select(.state | IN("Booted", "Booting", "Shutting Down")) | "\(.udid)\t\(.name)"'
}

mkdir -p "$(dirname "$lock")"
deadline=$((SECONDS + wait_s)) told=""
while :; do
  exec 9>>"$lock"
  left=$((deadline - SECONDS)); [ "$left" -gt 0 ] || left=0
  busy="another session is starting or testing on a simulator"
  if lockf -s -t "$left" 9; then
    if ! devices="$(live)"; then
      echo "sim-gate: cannot list simulators, so not starting one" >&2
      exit 69
    fi
    if [ -z "$devices" ] || { [ -n "$target" ] && cut -f1,2 <<<"$devices" | tr '\t' '\n' | grep -qxF -- "$target"; }; then
      break
    fi
    busy="$(tr '\t' ' ' <<<"$devices" | paste -sd, -)"
  fi
  exec 9>&-
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo "sim-gate: gave up after ${wait_s}s; still in use: $busy. Nothing was started. If you did not boot it, do not shut it down: do other work and retry later." >&2
    exit 75
  fi
  [ -n "$told" ] || echo "sim-gate: one simulator at a time; waiting for: $busy" >&2
  told=1
  sleep "${SIM_GATE_POLL:-5}"
done

# The lock is still held here. Children get fd 9 closed so nothing long-lived keeps it.
if [ "$mode" = test ] && [ -n "$target" ]; then
  if ! grep -qF -- "$target" <<<"$devices"; then
    "$real/xcrun" simctl boot "$target" 9>&- || exit
  fi
  exec 9>&-
  exec "$real/$tool" "$@"
fi
# Without an id, xcodebuild picks and boots the simulator itself, so hold the lock for the whole run.
"$real/$tool" "$@" 9>&-
