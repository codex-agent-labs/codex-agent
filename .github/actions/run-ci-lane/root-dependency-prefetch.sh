#!/usr/bin/env bash
# Fetch every root-build dependency once, strictly verified, before the Contract path's offline Gradle commands.
#
# S85 (job 148272987410, and S58 job 144603739802 at 21:15Z): Maven Central refused the Linux Kotlin/Native
# bundle (kotlin-native-prebuilt-2.3.10.pom, HTTP 429) to product-contracts for the whole 30-minute retry window.
# Those root builds were unverified, so they could never read Maven Central's mirror. Here the reviewed root
# pins are installed for one strict `help` build that resolves every configuration (root-dependency-prefetch.init.gradle),
# so gradle_retry.py reads the mirror first and switches hosts on refusal; every artifact and metadata file is
# pinned by sha256. The pins exist only during that build: the Contract product and every worker refuse untracked
# build policy in the checkout (S85 job 148249358603). The commands that follow run --offline through the
# offline-only mirror view, so they read what this fetch cached and never reach the network.
#
# S90 (job 150194343771): the build-logic suites' nested builds of the checkout and of the copied Contract run offline
# from this cache too, so the build-logic job prefetches here as well, with its own Gradle options (--no-daemon).
#
# Usage: bash .github/actions/run-ci-lane/root-dependency-prefetch.sh [extra init script in run-ci-lane/ | -gradle-option ...]
set -euo pipefail

lane=.github/actions/run-ci-lane
pins=gradle/verification-metadata.xml
if [ -e "$pins" ] || [ -L "$pins" ]; then
  echo "root-dependency-prefetch: $pins must not exist outside the prefetch" >&2
  exit 1
fi
init=(--init-script "$PWD/$lane/root-dependency-prefetch.init.gradle")
options=()
for argument in "$@"; do
  case "$argument" in
    -*) options+=("$argument") ;;
    *) init+=(--init-script "$PWD/$lane/$argument") ;;
  esac
done
cp "$lane/root-configuration-verification-metadata.xml" "$pins"
trap 'rm -f "$pins"' EXIT
python3 -B "$lane/gradle_retry.py" ./gradlew --dependency-verification=strict --no-configuration-cache \
  ${options[@]+"${options[@]}"} "${init[@]}" help --stacktrace
