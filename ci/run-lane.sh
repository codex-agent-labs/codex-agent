#!/usr/bin/env bash
set -euo pipefail

lane=${1:?lane is required}
build=${CI_LANE_BUILD:-false}
test_lane=${CI_LANE_TEST:-false}
metadata=${CI_LANE_METADATA:-false}
commit=${CI_VALIDATION_COMMIT:?validation commit is required}
tree=${CI_VALIDATION_TREE:?validation tree is required}
args=(--build-cache --parallel --stacktrace -PcodexAgent.candidateCommit="$commit" -PcodexAgent.candidateTree="$tree")
[ -z "${IOS_NATIVE_EVIDENCE:-}" ] || args+=(-PcodexAgent.iosNativeEvidenceDirectory="$IOS_NATIVE_EVIDENCE")
[ -z "${IOS_DEVICE_FRAMEWORK:-}" ] || args+=(-PcodexAgent.iosDeviceFrameworkDirectory="$IOS_DEVICE_FRAMEWORK")
[ -z "${IOS_SIMULATOR_FRAMEWORK:-}" ] || args+=(-PcodexAgent.iosSimulatorFrameworkDirectory="$IOS_SIMULATOR_FRAMEWORK")
[ -z "${IOS_DEVICE_RUST_EVIDENCE:-}" ] || args+=(-PcodexAgent.iosDeviceRustEvidenceDirectory="$IOS_DEVICE_RUST_EVIDENCE")
[ -z "${IOS_SIMULATOR_RUST_EVIDENCE:-}" ] || args+=(-PcodexAgent.iosSimulatorRustEvidenceDirectory="$IOS_SIMULATOR_RUST_EVIDENCE")
[ -z "${MAVEN_REPOSITORY:-}" ] || args+=(-PcodexAgent.mavenRepositoryDirectory="$MAVEN_REPOSITORY")
[ -z "${DESKTOP_CLASSIFIERS:-}" ] || args+=(-PcodexAgent.desktopClassifierDirectory="$DESKTOP_CLASSIFIERS")
[ -z "${ANDROID_RELEASE_AAR:-}" ] || args+=(-PcodexAgent.importedAndroidReleaseAar="$ANDROID_RELEASE_AAR")
[ -z "${ANDROID_EVIDENCE:-}" ] || args+=(-PcodexAgent.androidRuntimeEvidenceDirectory="$ANDROID_EVIDENCE")

# Every lane build repeats only a dependency resolution refused by a repository (429/5xx/timeout); see
# .github/actions/run-ci-lane/gradle_retry.py. Test failures, verification refusals and all other failures are never repeated.
gradlew() { python3 -B "$PWD/.github/actions/run-ci-lane/gradle_retry.py" --prefetch-on-refusal ./gradlew "$@"; }
# The Contract path reads only what root-dependency-prefetch.sh fetched (strictly verified, mirrored; S85 job
# 148272987410): --offline never reaches the network, and the offline-only mirror view lets Gradle read entries
# cached under Maven Central's mirror (S72).
offline_gradlew() {
  python3 -B "$PWD/.github/actions/run-ci-lane/gradle_retry.py" ./gradlew --offline \
    --init-script "$PWD/.github/actions/run-ci-lane/maven-central-mirror-offline.init.gradle" "$@"
}

case "$lane" in
  contracts)
    # Always: the action's Contract binary phase (ciProductPhase) runs offline after this lane in the same job.
    bash .github/actions/run-ci-lane/root-dependency-prefetch.sh release_tooling.init.gradle
    if [ "$build" = true ] || [ "$test_lane" = true ]; then
      contract_tasks=(
        :codex-agent-core:verifyKotlinBindingParity
      )
      [ "$build" != true ] || contract_tasks=(:codex-agent-core:verifyProtocolSource "${contract_tasks[@]}")
      offline_gradlew "${contract_tasks[@]}" "${args[@]}"
    fi
    [ "$build" != true ] || offline_gradlew --init-script "$PWD/.github/actions/run-ci-lane/release_tooling.init.gradle" :build-logic:releaseToolingJar --stacktrace
    if [ "$test_lane" = true ]; then
      offline_gradlew :codex-agent-core:jvmTest :tooling:protocol-generator:test "${args[@]}"
    fi
    ;;
  android)
    tasks=()
    if [ "$build" != true ] && [ "${CI_PRODUCTION_REUSED:-false}" != true ]; then build=true; fi
    [ "$build" != true ] || tasks+=(
      :codex-agent-runtime-android:assembleRelease
      :tooling:android-runtime-evidence:assembleDebug
      :tooling:android-runtime-evidence:assembleDebugAndroidTest
    )
    [ "$test_lane" != true ] || tasks+=(:codex-agent-runtime-android:testDebugUnitTest)
    [ "$metadata" != true ] || tasks+=(:codex-agent-runtime-android:lintRelease)
    # S88 (job 149666893413): Maven Central refused this unverified build (HTTP 429) for the whole retry window. It
    # now runs strictly against the reviewed root pins, mirror first (strict-root-build.sh); the pins cover every
    # task above, including the aapt2 binary the Android Gradle plugin resolves only at execution time.
    bash .github/actions/run-ci-lane/strict-root-build.sh "${tasks[@]}" "${args[@]}"
    ;;
  ios-native-tests)
    [ "$test_lane" != true ] || gradlew :codex-agent-runtime-ios:exportCodexAgentIosNativeTestsProof "${args[@]}"
    ;;
  ios-rust-device)
    [ "$build" != true ] || gradlew :codex-agent-runtime-ios:verifyAppleToolchain \
      :codex-agent-runtime-ios:exportCodexAgentIosArm64RustSlice "${args[@]}"
    ;;
  ios-rust-simulator)
    [ "$build" != true ] || gradlew :codex-agent-runtime-ios:verifyAppleToolchain \
      :codex-agent-runtime-ios:exportCodexAgentIosSimulatorArm64RustSlice "${args[@]}"
    ;;
  ios-framework-device)
    [ "$build" != true ] || gradlew :codex-agent-runtime-ios:linkReleaseFrameworkIosArm64 "${args[@]}"
    ;;
  ios-framework-simulator)
    [ "$build" != true ] || gradlew :codex-agent-runtime-ios:linkReleaseFrameworkIosSimulatorArm64 "${args[@]}"
    ;;
  ios-kotlin-tests)
    [ "$test_lane" != true ] || gradlew :codex-agent-runtime-ios:iosSimulatorArm64Test "${args[@]}"
    ;;
  ios-swift-build)
    [ "$build" != true ] || gradlew :codex-agent-runtime-ios:verifyCodexAgentSwiftSimulatorCompilation "${args[@]}"
    [ "$test_lane" != true ] || gradlew :codex-agent-runtime-ios:verifyCodexAgentSwiftSimulatorCompilation "${args[@]}"
    ;;
  ios-swift-tests)
    [ "$test_lane" != true ] || gradlew \
      :codex-agent-runtime-ios:generateCodexAgentAppleBindingEvidence "${args[@]}"
    ;;
  ios-package)
    tasks=()
    [ "$build" != true ] || tasks+=(
      :codex-agent-runtime-ios:packageCodexAgentSwiftPackageBinary
      :codex-agent-runtime-ios:verifyIosDeploymentTargets
      :codex-agent-runtime-ios:verifyIosLicensePackaging
      :codex-agent-runtime-ios:verifyIosReleaseBudgets
    )
    # The Package.swift checksum is enforced on the authenticated release archive by the SDK iOS package phase
    # (exportCodexAgentIosVerifiedDistribution -> verifyCodexAgentRemoteSwiftPackage). This lane archive has no
    # sdk-compatibility.json, so its checksum can never equal Package.swift (FU-01); the lane records it only.
    [ "$metadata" != true ] || tasks+=(
      :codex-agent-runtime-ios:generateCodexAgentSwiftPackageChecksum
      :codex-agent-runtime-ios:verifyIosReleaseBudgets
    )
    if [ "$metadata" = true ] && [ "$build" != true ]; then
      shopt -s nullglob
      archives=(codex-agent-runtime-ios/build/distributions/CodexAgent-*.xcframework.zip)
      test "${#archives[@]}" -eq 1
      export CODEX_AGENT_IMPORTED_SWIFT_ZIP="$PWD/${archives[0]}"
      metrics=codex-agent-runtime-ios/build/reports/ios-release/artifact-metrics.json
      if [ -f "$metrics" ]; then
        mkdir -p build/ci
        cp "$metrics" build/ci/imported-ios-artifact-metrics.json
        export CODEX_AGENT_IMPORTED_IOS_METRICS="$PWD/build/ci/imported-ios-artifact-metrics.json"
      fi
    fi
    [ "${#tasks[@]}" -eq 0 ] || gradlew "${tasks[@]}" "${args[@]}"
    ;;
  ios-privacy-metrics)
    tasks=()
    [ "$test_lane" != true ] || tasks+=(:codex-agent-runtime-ios:collectIosPrivacyEvidence)
    if [ "$metadata" = true ] || [ "$test_lane" = true ]; then
      tasks+=(
        :codex-agent-runtime-ios:generateIosPrivacyRequiredReasonReview
        :codex-agent-runtime-ios:verifyIosPrivacyManifest
      )
    fi
    if [ "$metadata" = true ] && [ "$test_lane" != true ]; then
      privacy=codex-agent-runtime-ios/build/reports/ios-release/privacy
      if [ -f "$privacy/policy.json" ] && [ -f "$privacy/evidence.json" ]; then
        export CODEX_AGENT_IMPORTED_PRIVACY_EVIDENCE="$PWD/$privacy"
      fi
    fi
    [ "${#tasks[@]}" -eq 0 ] || gradlew "${tasks[@]}" "${args[@]}"
    ;;
  consumer-common) gradlew verifyStagedKmpConsumerCommon "${args[@]}" ;;
  consumer-android)
    case "${CODEX_AGENT_ANDROID_INSTALLED_CONSUMER:-false}" in
      false) gradlew verifyStagedKmpConsumerAndroid "${args[@]}"; exit ;;
      true) ;;
      *) echo 'Unsupported installed Android consumer selection' >&2; exit 1 ;;
    esac
    completion=(--completed-frozen-policy "${CODEX_AGENT_COMPLETED_REUSE_POLICY:?approved native policy is required}")
    if [ -n "${SDK_STATE_SDK_WAVE:-}" ]; then
      completion+=(--sdk-state-wave "$SDK_STATE_SDK_WAVE")
    fi
    python3 -B -m ci.sdk_completion capture \
      --plan "$PWD/build/ci/impact-plan.json" \
      --destination "$PWD/build/ci/android-installed-consumer" \
      --artifact-id "${SDK_STATE_ARTIFACT_ID:?completed SDK state is required}" \
      --artifact-sha256 "${SDK_STATE_ARTIFACT_SHA256:?completed SDK digest is required}" \
      --state-wave "${SDK_STATE_WAVE:?completed state wave is required}" \
      --trusted-workflow-sha "${TRUSTED_WORKFLOW_SHA:?current publisher is required}" \
      --repository-root "$PWD" --github-output "${GITHUB_OUTPUT:?GitHub output is required}" \
      --android-installed-consumer "${completion[@]}"
    ;;
  consumer-desktop) gradlew verifyStagedKmpConsumerDesktop "${args[@]}" ;;
  consumer-ios-device) gradlew verifyStagedKmpConsumerIosDevice "${args[@]}" ;;
  consumer-ios-simulator) gradlew verifyStagedKmpConsumerIosSimulator "${args[@]}" ;;
  consumer-node-js) gradlew verifyStagedKmpConsumerNodeJs "${args[@]}" ;;
  consumer-node-wasm) gradlew verifyStagedKmpConsumerNodeWasm "${args[@]}" ;;
  *) echo "Unknown CI lane: $lane" >&2; exit 2 ;;
esac
