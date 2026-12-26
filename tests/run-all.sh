#!/usr/bin/env bash
# Run every tests/test_*.sh in parallel, one line per test, one summary.
# usage: tests/run-all.sh [--noclaude] [--live] [-j N] [--class linux|mac] [--shard I/N | --list-shards N] [pattern]
#   --noclaude  PATH = a folder this script builds (python3 + cc symlinks only) + /usr/bin:/bin:/usr/sbin:/sbin,
#               so there is no `claude` on PATH (tests that need the stub build their own).
#   --live      also run the live tests (marked "# LIVE-TEST"; they touch the real factory home), serially, after the rest.
#   --shard I/N run only share I of N (1-based): every test lands in exactly one share, balanced by the time table SHARD_WEIGHTS
#               below (CI runs one share per job). --list-shards N prints each share's tests and exits (nothing is run).
#   --class C   only the tests tests/classes.txt lists as C; stops when a test file is not listed there (CI's Linux job runs --class linux).
#   -j N        parallel jobs (default: CPU count, at most 6).   pattern: only tests whose file name contains it.
# Each run has its own temp folder (mktemp), so two run-alls at once share no path. Every test's full log is kept there.
# Exit 0 only if every test ran, exited 0, printed no FAIL line and printed at least one ok line (or SKIP and nothing else).
# A test that cannot run (no result, timeout, no ok lines) is a FAIL, never an ok. Per-test limit: FACTORY_TEST_TIMEOUT s (RUNALL_TIMEOUT also works; default 1200, 1500 when CI=true): a test that hangs has its whole
# process group killed, prints TIMEOUT and the last 60 lines of its log, and the summary still comes. With CI=true a test's progress lines
# (HH:MM:SS test_NN: ...) are also printed to the job output as they happen.
set -u
SELF="$(cd "$(dirname "$0")" && pwd -P)/$(basename "$0")"
ROOT="$(cd "$(dirname "$SELF")/.." && pwd -P)"

if [ "${1:-}" = --one ]; then  # internal: run one test, write its result file
  name="$2"; RES="$RUN/res/$name"; log="$RUN/logs/$name.log"
  case "$name" in *.py) cmd=("$PYBIN" "$ROOT/tests/$name");; *) cmd=(bash "$ROOT/tests/$name");; esac
  # Per-test limit: FACTORY_TEST_TIMEOUT s; else RUNALL_TIMEOUT; else 1500 on CI (a stuck test must leave time for the summary
  # inside the 45-minute job), else 1200.
  LIMIT="${FACTORY_TEST_TIMEOUT:-${RUNALL_TIMEOUT:-$([ "${CI:-}" = true ] && echo 1500 || echo 1200)}}"
  t0=$(date +%s)
  # The test runs in its OWN session (macOS has no setsid command): pid = process group id, so on a timeout, or when the test
  # ends, everything it started (python heredocs, sandbox-exec, uv, listeners) is killed with it, never left holding the log.
  ( cd "$ROOT" && exec "$PYBIN" -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' "${cmd[@]}" ) >"$log" 2>&1 </dev/null &
  pid=$!
  ( sleep "$LIMIT"; [ -e "$RES.done" ] && exit 0; : > "$RES.timeout"; kill -TERM -- "-$pid" 2>/dev/null; sleep 5; kill -KILL -- "-$pid" 2>/dev/null ) >/dev/null 2>&1 &
  wd=$!
  if [ "${CI:-}" = true ]; then  # CI: the test's progress lines (HH:MM:SS test_NN: ...) also go to the job output while it runs
    "$PYBIN" -c '
import os, re, sys, time
log, name, done, limit = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4]) + 30
pat, pos, end = re.compile(r"^\d\d:\d\d:\d\d test_\w+:"), 0, time.time() + limit
while True:
    finished = os.path.exists(done)
    try:
        with open(log, "rb") as f:
            f.seek(pos); data = f.read(); pos += len(data)
    except OSError:
        data = b""
    for line in data.decode("utf-8", "replace").splitlines():
        if pat.match(line):
            print(f"{name}: {line}", flush=True)
    if finished or time.time() > end:
        break
    time.sleep(1)
' "$log" "$name" "$RES.done" "$LIMIT" &
    streamer=$!
  fi
  { wait "$pid"; rc=$?; } 2>/dev/null
  : > "$RES.done"  # before the watchdog is stopped: a stopped sleep must not look like the limit
  pkill -P "$wd" 2>/dev/null; kill "$wd" 2>/dev/null; wait "$wd" 2>/dev/null
  kill -TERM -- "-$pid" 2>/dev/null; sleep 0.2; kill -KILL -- "-$pid" 2>/dev/null  # anything the test left running
  [ -z "${streamer:-}" ] || wait "$streamer" 2>/dev/null
  if [ -e "$RES.timeout" ]; then
    echo "TIMEOUT $name after $LIMIT s; the last 60 lines of its log:"; tail -n 60 "$log" | sed 's/^/  | /'
  fi
  nok=$(grep -cE '^(ok|PASS) ' "$log"); nfail=$(grep -cE '^(FAIL|not ok)' "$log")
  status=PASS; note=""
  if [ -e "$RES.timeout" ]; then status=FAIL; note="timed out"
  elif [ "$rc" != 0 ]; then status=FAIL; note="exit $rc"
  elif [ "$nfail" != 0 ]; then status=FAIL; note="prints FAIL"
  elif [ "$nok" = 0 ]; then
    if grep -q '^SKIP' "$log"; then status=SKIP; note="$(grep -m1 '^SKIP' "$log")"; else status=FAIL; note="no ok line (nothing was checked)"; fi
  fi
  secs=$(( $(date +%s) - t0 ))
  printf '%s %s %s %s %s %s\n' "$status" "$nok" "$nfail" "$secs" "$name" "$note" > "$RES"
  printf '%-4s %-30s ok %3d  FAIL %2d  %4ds  %s\n' "$status" "$name" "$nok" "$nfail" "$secs" "$note"
  exit 0
fi

JOBS=""; NOCLAUDE=0; LIVE=0; PATTERN=""; SHARD=""; LISTSH=""; CLASS=""
while [ $# -gt 0 ]; do
  case "$1" in
    --noclaude) NOCLAUDE=1;; --live) LIVE=1;;
    --shard) SHARD="${2:-}"; shift;;
    --class) CLASS="${2:-}"; shift; case "$CLASS" in linux|mac) ;; *) echo "run-all: --class needs linux or mac" >&2; exit 2;; esac;;
    --list-shards) LISTSH="${2:-}"; shift;;
    -j) JOBS="${2:-}"; shift;;
    -j*) JOBS="${1#-j}";;
    -h|--help) sed -n 2,12p "$SELF"; exit 0;;
    -*) echo "run-all: unknown option $1" >&2; exit 2;;
    *) PATTERN="$1";;
  esac; shift
done
# Machine limit (not an item cap): at most 2 full suites at once on one Mac. More starve each other;
# seven at once stalled every PR for about 18 h (2026-12-18). Warn only; a third suite still runs.
full_suites() {  # pids of other full run-all suites (a function: bash 3.2 can't parse case inside $(...))
  pgrep -f 'tests/run-all\.sh' 2>/dev/null | while read -r p; do
    [ "$p" = $$ ] && continue; c=$(ps -o command= -p "$p" 2>/dev/null) || continue
    pc=$(ps -o command= -p "$(ps -o ppid= -p "$p" | tr -d ' ')" 2>/dev/null)
    case "$pc" in *"bash -c"*|*"zsh -c"*) ;; *run-all.sh*) continue;; esac  # a suite's own subshells and workers
    case "$c" in *" --one"*|*"bash -c"*|*"zsh -c"*) ;; *run-all.sh*) echo "$p";; esac
  done
}
others=$(full_suites | wc -l | tr -d ' ')
if [ -z "$PATTERN" ] && [ "${others:-0}" -ge 2 ]; then
  echo "run-all: WARNING: $others other full test suites are running on this machine; at most 2 at once. This one may be slow." >&2
fi

if [ -z "$JOBS" ]; then
  JOBS="$(sysctl -n hw.ncpu 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null || echo 4)"
  [ "$JOBS" -gt 6 ] 2>/dev/null && JOBS=6
fi
case "$JOBS" in ''|*[!0-9]*|0) echo "run-all: -j needs a positive number" >&2; exit 2;; esac

RUN="$(mktemp -d "${TMPDIR:-/tmp}/factory-runall.XXXXXX")" && RUN="$(cd "$RUN" && pwd -P)" || { echo "run-all: cannot make a temp dir" >&2; exit 1; }
mkdir -p "$RUN/res" "$RUN/logs" || exit 1
PYBIN="$(command -v python3)" || { echo "run-all: no python3" >&2; exit 1; }
# The real uv, found before --noclaude narrows PATH: tests that run real uv use $FACTORY_TEST_UV (else look in the usual places).
if [ -z "${FACTORY_TEST_UV:-}" ] && command -v uv >/dev/null 2>&1; then FACTORY_TEST_UV="$(command -v uv)"; fi
export FACTORY_TEST_UV="${FACTORY_TEST_UV:-}"
if [ "$NOCLAUDE" = 1 ]; then
  mkdir -p "$RUN/nobin"; ln -s "$PYBIN" "$RUN/nobin/python3"
  CC="$(command -v cc)" && ln -s "$CC" "$RUN/nobin/cc"
  export PATH="$RUN/nobin:/usr/bin:/bin:/usr/sbin:/sbin"
  if command -v claude >/dev/null 2>&1; then echo "run-all: claude is still on PATH ($(command -v claude)); refusing" >&2; exit 1; fi
fi
export RUN ROOT PYBIN

# Shards (CI): seconds a test took on a GitHub macOS runner (macos-15-intel, the slower of CI runs 50942942679 and 50948360816, 2026-12-22, -j 3); any test not listed counts SHARD_DEFAULT. Longest first,
# each into the lightest share, so a new test lands in a share by itself and none can be forgotten.
SHARD_DEFAULT=10
SHARD_WEIGHTS="test_update.sh=275 test_lib_prepare_uv.sh=95 test_lib_sandbox.sh=40 test_login.sh=17 test_ci_scope.sh=12 test_status.sh=11 test_contracts.sh=8 test_board_views.sh=5 test_gh_core.sh=5 test_readiness.sh=5 test_source_scans.sh=4 test_board_fields.sh=3 test_models.sh=3 test_gh_projects.sh=2 test_ontology.sh=2 test_skeleton.sh=2 test_config.sh=1"
shard_plan() {  # <N> <tests...>: prints "<share> <test>" lines
  "$PYBIN" -I -c '
import os, sys
n, tests = int(sys.argv[1]), sys.argv[2:]
w = dict(x.split("=") for x in os.environ["SW"].split())
cost = lambda t: int(w.get(t, os.environ["SD"]))
load, out = [0] * n, []
for t in sorted(tests, key=lambda t: (-cost(t), t)):
    i = load.index(min(load)); load[i] += cost(t); out.append((i + 1, t))
for i, t in sorted(out):
    print(i, t)
' "$@"
}
export SW="$SHARD_WEIGHTS" SD="$SHARD_DEFAULT"
if [ -n "$LISTSH" ] || [ -n "$SHARD" ]; then
  case "${LISTSH:-${SHARD#*/}}" in ''|*[!0-9]*|0) echo "run-all: --shard I/N and --list-shards N need positive numbers" >&2; exit 2;; esac
fi
if [ -n "$LISTSH" ]; then
  ALLT=(); for f in "$ROOT"/tests/test_*.sh "$ROOT"/tests/test_*.py; do [ -e "$f" ] && ALLT+=("$(basename "$f")"); done
  shard_plan "$LISTSH" "${ALLT[@]}"; exit 0
fi
ALL=(); LIVEL=()
for f in "$ROOT"/tests/test_*.sh "$ROOT"/tests/test_*.py; do
  [ -e "$f" ] || continue; n="$(basename "$f")"
  case "$n" in *"$PATTERN"*) ;; *) continue;; esac
  if grep -q '^# LIVE-TEST' "$f"; then LIVEL+=("$n"); else ALL+=("$n"); fi
done
if [ -n "$CLASS" ]; then  # keep only the tests of this class
  OFCLASS=" $(cd "$ROOT" && "$PYBIN" -I tools/ci_scope.py tests "$CLASS")" || { echo "run-all: --class $CLASS: fix tests/classes.txt" >&2; exit 1; }
  OFCLASS="$(printf '%s' "$OFCLASS" | tr '\n' ' ') "
  KEEP=(); for n in ${ALL[@]+"${ALL[@]}"}; do case "$OFCLASS" in *" $n "*) KEEP+=("$n");; esac; done
  ALL=(${KEEP[@]+"${KEEP[@]}"}); LIVEL=()
fi
if [ -n "$SHARD" ]; then  # keep only this share of the tests (live tests are never part of a share)
  case "$SHARD" in [0-9]*/[0-9]*) ;; *) echo "run-all: --shard needs I/N" >&2; exit 2;; esac
  SI="${SHARD%/*}"; SN="${SHARD#*/}"; [ "$SI" -ge 1 ] && [ "$SI" -le "$SN" ] || { echo "run-all: --shard I/N needs 1 <= I <= N" >&2; exit 2; }
  MINE=" $(shard_plan "$SN" ${ALL[@]+"${ALL[@]}"} ${LIVEL[@]+"${LIVEL[@]}"} | awk -v i="$SI" '$1 == i {print $2}' | tr '\n' ' ')"
  KEEP=(); for n in ${ALL[@]+"${ALL[@]}"}; do case "$MINE" in *" $n "*) KEEP+=("$n");; esac; done
  ALL=(${KEEP[@]+"${KEEP[@]}"}); LIVEL=()
fi
[ $(( ${#ALL[@]} + ${#LIVEL[@]} )) -gt 0 ] || { echo "run-all: no test matches '$PATTERN'"; exit 1; }
[ -n "$LISTSH" ] || [ "$LIVE" = 1 ] || [ ${#LIVEL[@]} = 0 ] || echo "skipped (live, use --live): ${LIVEL[*]}"
# the slowest first (SHARD_WEIGHTS is in that order), so the parallel run does not end waiting on one of them started last
ORDER=(); for slow in $SHARD_WEIGHTS; do
  for n in ${ALL[@]+"${ALL[@]}"}; do [ "$n" = "${slow%=*}" ] && ORDER+=("$n"); done; done
for n in ${ALL[@]+"${ALL[@]}"}; do case " ${ORDER[*]+"${ORDER[*]}"} " in *" $n "*) ;; *) ORDER+=("$n");; esac; done
ALL=(${ORDER[@]+"${ORDER[@]}"})
WANT=("${ALL[@]+"${ALL[@]}"}"); [ "$LIVE" = 1 ] && WANT+=("${LIVEL[@]+"${LIVEL[@]}"}")

T0=$(date +%s)
echo "run-all: ${#WANT[@]} tests, -j $JOBS$([ "$NOCLAUDE" = 1 ] && echo ', no claude on PATH'), logs in $RUN/logs"
[ ${#ALL[@]} = 0 ] || printf '%s\n' "${ALL[@]}" | xargs -P "$JOBS" -n 1 bash "$SELF" --one
if [ "$LIVE" = 1 ]; then for n in ${LIVEL[@]+"${LIVEL[@]}"}; do bash "$SELF" --one "$n"; done; fi
WALL=$(( $(date +%s) - T0 ))

tests=0; ok=0; fail=0; failed=0; skipped=0; bad=()
for n in "${WANT[@]}"; do
  tests=$((tests + 1))
  if [ -s "$RUN/res/$n" ]; then read -r st nok nfail secs _ < "$RUN/res/$n"; else st=FAIL; nok=0; nfail=0; echo "FAIL $n: no result (the runner could not run it)"; fi
  ok=$((ok + nok)); fail=$((fail + nfail))
  case "$st" in PASS) ;; SKIP) skipped=$((skipped + 1));; *) failed=$((failed + 1)); bad+=("$n");; esac
done
echo "----"
echo "tests $tests  failed $failed  skipped $skipped  ok-lines $ok  FAIL-lines $fail  wall ${WALL}s"
for n in ${bad[@]+"${bad[@]}"}; do
  echo "FAILED: $n  log: $RUN/logs/$n.log"
  # Show each FAIL line with the output just before it, so a CI run says what broke (its temp logs are gone after).
  grep -n -B15 '^FAIL ' "$RUN/logs/$n.log" 2>/dev/null | tail -n 120 | sed 's/^/  | /'
done
[ "$failed" = 0 ]
