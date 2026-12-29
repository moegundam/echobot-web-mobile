#!/bin/sh
# Both suites read the same build. Keep profiles, temporary files and reports separate.
set -eu
umask 077
root=$(mktemp -d "${TMPDIR:-/tmp}/echobot-suites.XXXXXXXX")
mkdir -p "$root/unit/home" "$root/unit/tmp" "$root/browser/home" "$root/browser/tmp" ci-output

# Keep WebKit's rendering checks clear of the CPU-heavy application tests.
# Collect both reports even when the first suite fails.
unit_status=0
browser_status=0
HOME="$root/unit/home" TMPDIR="$root/unit/tmp" \
    python -m pytest -q -p no:cacheprovider --junitxml=ci-output/junit.xml \
        -o 'python_files=test_*.py *_test.py rc_upgrade.py' || unit_status=$?
HOME="$root/browser/home" TMPDIR="$root/browser/tmp" \
    python -m pytest -q -p no:cacheprovider --junitxml=ci-output/browser.xml \
        tests/ci_browser.py tests/rc_compatibility.py || browser_status=$?
printf 'General tests exit %s, browser tests exit %s\n' "$unit_status" "$browser_status"
test "$unit_status" -eq 0 && test "$browser_status" -eq 0
