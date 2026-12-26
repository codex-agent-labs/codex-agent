#!/usr/bin/env bash
# Run one root build strictly verified against the root build's tracked pins, reading Maven Central's mirror first.
#
# S88 (job 149666893413): Maven Central refused the android lane's unverified root build (HTTP 429) for the whole
# 30-minute retry window, and an unverified build never reads the mirror. Here the build runs
# --dependency-verification=strict through gradle_retry.py, which reads the mirror first and switches hosts on
# refusal; every artifact and metadata file is pinned by sha256 in the root build's own tracked pins
# (gradle/verification-metadata.xml, 9.5.8 step 1). The build resolves its own dependencies, so what the Android Gradle plugin resolves only at execution
# time (aapt2, in a detached configuration the prefetch's configuration walk never sees) is fetched and verified too.
# The Contract product and the workers keep prefetch + --offline (root-dependency-prefetch.sh).
#
# Usage: bash .github/actions/run-ci-lane/strict-root-build.sh <gradle arguments...>
set -euo pipefail

lane=.github/actions/run-ci-lane
pins=gradle/verification-metadata.xml
if [ -L gradle ] || [ -L "$pins" ] || [ ! -f "$pins" ]; then
  echo "strict-root-build: the root build's pins ($pins) must be the tracked regular file" >&2
  exit 1
fi
python3 -B "$lane/gradle_retry.py" ./gradlew --dependency-verification=strict "$@"
