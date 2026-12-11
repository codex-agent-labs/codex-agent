#!/usr/bin/env bash
# Run one root build strictly verified against the reviewed root pins, reading Maven Central's mirror first.
#
# S88 (job 149666893413): Maven Central refused the android lane's unverified root build (HTTP 429) for the whole
# 30-minute retry window, and an unverified build never reads the mirror. Here the reviewed root pins are installed
# for this one build (as root-dependency-prefetch.sh installs them for its `help` build) and the build runs
# --dependency-verification=strict through gradle_retry.py, which reads the mirror first and switches hosts on
# refusal; every artifact and metadata file is pinned by sha256. The build resolves its own dependencies, so what the
# Android Gradle plugin resolves only at execution time (aapt2, in a detached configuration the prefetch's
# configuration walk never sees) is fetched and verified too. Use it only for builds that accept the pins file in
# the checkout: the Contract product and every worker refuse untracked build policy (prefetch + --offline instead).
#
# Usage: bash .github/actions/run-ci-lane/strict-root-build.sh <gradle arguments...>
set -euo pipefail

lane=.github/actions/run-ci-lane
pins=gradle/verification-metadata.xml
if [ -e "$pins" ] || [ -L "$pins" ]; then
  echo "strict-root-build: $pins must not exist outside a strict root build" >&2
  exit 1
fi
cp "$lane/root-configuration-verification-metadata.xml" "$pins"
trap 'rm -f "$pins"' EXIT
python3 -B "$lane/gradle_retry.py" ./gradlew --dependency-verification=strict "$@"
