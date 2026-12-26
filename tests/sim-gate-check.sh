#!/bin/bash
# Checks scripts/sim-gate.sh against a fake xcrun/xcodebuild. Boots no real simulator.
set -u
gate="$(cd "$(dirname "$0")/.." && pwd)/scripts/sim-gate.sh"
t="$(mktemp -d)"; trap 'rm -rf "$t"' EXIT
mkdir "$t/real" "$t/path" "$t/on"
ln -s "$gate" "$t/path/xcrun"; ln -s "$gate" "$t/path/xcodebuild"
cat >"$t/real/xcrun" <<'EOF'
#!/bin/bash
on="$(dirname "$0")/../on"
case "$2" in
  list) ls "$on" | jq -Rn '{devices:{r:[inputs|{udid:.,name:("n-"+.),state:"Booted"}]}}' ;;
  boot) sleep 0.2; touch "$on/$3"; ls "$on" | wc -l >>"$on/../peak" ;;
  *) echo "real $*" ;;
esac
EOF
printf '#!/bin/bash\necho "xcodebuild $*"\n' >"$t/real/xcodebuild"
chmod +x "$t/real/"*
export OMPCODE=1 SIM_GATE_BIN="$t/real" SIM_GATE_LOCK="$t/lock" SIM_GATE_WAIT=1 SIM_GATE_POLL=0.1
x="$t/path/xcrun"; b="$t/path/xcodebuild"; fails=0
is() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: got '$2', want '$3'"; fails=1; fi; }
sim='platform=iOS Simulator'

"$x" simctl boot A; is "first boot allowed" "$?" 0
"$x" simctl boot B 2>/dev/null; is "second boot refused" "$?" 75
"$x" simctl bootstatus B -b 2>/dev/null; is "bootstatus -b refused" "$?" 75
"$x" simctl boot A; is "already booted device passes" "$?" 0
OMPCODE='' "$x" simctl boot H; is "outside omp untouched" "$?" 0; rm "$t/on/H"
is "other commands pass" "$("$x" simctl io A x)" "real simctl io A x"
is "test on booted device, clones off" "$("$b" -parallel-testing-enabled YES -destination "$sim,id=A" test)" \
  "xcodebuild -parallel-testing-enabled NO -destination $sim,id=A test"
"$b" -destination "$sim,id=B" test 2>/dev/null; is "test on second device refused" "$?" 75
"$x" xcodebuild -destination "$sim,name=Z" test 2>/dev/null; is "test by name refused while busy" "$?" 75
"$b" -destination "$sim,id=B" build >/dev/null; is "build is not gated" "$?" 0
"$b" -destination "$sim,id=A" -destination "$sim,id=B" test 2>/dev/null; is "two destinations refused" "$?" 64
(sleep 0.5; rm "$t/on/A") & SIM_GATE_WAIT=5 "$x" simctl boot B 2>/dev/null; is "waits, then boots" "$?" 0
rm -f "$t/on/"* "$t/peak"
for i in 1 2 3 4 5 6; do "$x" simctl boot "R$i" 2>/dev/null & done; wait
is "six at once boot only one" "$(ls "$t/on" | wc -l | tr -d ' ')" 1
exit "$fails"
