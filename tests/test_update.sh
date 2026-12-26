#!/usr/bin/env bash
# `factory update` (control/update.py) with real launchd jobs: runs tests/factory/test_update.py as a script. The jobs have labels of
# their own that start with $FACTORY_TEST_JOBS, a temporary home and a folder of their own for the launchd files. Whatever ends the test,
# the trap removes them.
set -u
cd "$(dirname "$0")/.."
[ "$(uname)" = Darwin ] || { echo "SKIP update: it needs launchd and sandbox-exec (macOS)"; exit 0; }
. tests/tmpdir.sh  # an area may not sit in the per-user temp folder
export FACTORY_TEST_JOBS="com.agent-factory.test-$$-"
remove_jobs() {
  launchctl list | awk -v jobs="$FACTORY_TEST_JOBS" 'index($3, jobs) == 1 {print $3}' | while read -r job; do
    launchctl bootout "gui/$(id -u)/$job"
  done
}
trap remove_jobs EXIT
python3 -I tests/factory/test_update.py "$@"  # words: only the tests with one of them in the name
