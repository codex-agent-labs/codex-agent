import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue

class NodeDesktopWorkflowContractTest {
    private val repository = ReleaseWorkflowFixture.repository
    private val workflows = ReleaseWorkflowFixture.workflows
    private val driver = repository.resolve("ci/run-lane.sh").readText()

    // The portable, node-js, node-wasm and desktop-* lanes cannot execute since 1a805028, so their driver cases and
    // jobs are gone. On the retained route their duties are the reviewed Runtime record, retained-native-source and
    // retained Node-JS; a plan that still schedules one of them stops in route_reasons.py (dead-legacy-lane).
    private val legacyRuntimeLanes = listOf(
        "portable", "node-js", "node-wasm", "desktop-macos-arm64", "desktop-macos-x64",
        "desktop-linux-arm64", "desktop-linux-x64", "desktop-windows-x64",
    )

    @Test
    fun `legacy Runtime lanes have no driver case and desktop evidence keeps only retained native source`() {
        legacyRuntimeLanes.forEach { lane -> assertFalse("\n  $lane)" in driver, lane) }
        assertFalse("runtime_gradle" in driver)
        assertFalse("run_desktop" in driver)
        val desktop = workflows.getValue("desktop-runtime-evidence.yml")
        val jobs = Regex("(?m)^  ([a-z0-9-]+):$").findAll(desktop.substringAfter("\njobs:\n")).map { it.groupValues[1] }
        assertEquals(listOf("retained-native-source"), jobs.toList())
        assertFalse("uses: ./.github/actions/run-ci-lane" in desktop)
        assertFalse("setup-sccache" in desktop)
        assertFalse("linuxArm64" in desktop)
        val ci = workflows.getValue("product-validation.yml")
        assertFalse("\n  desktop:\n" in ci)
        assertFalse("\n  product:\n" in ci)
        val sdkValidation = ci.substringAfter("\n  sdk-native-validation:").substringBefore("\n  sdk-collect-7:")
        assertTrue("uses: ./.github/actions/sdk-native-validation-worker" in sdkValidation)
        assertTrue("runs-on: ${'$'}{{ matrix.runner }}" in sdkValidation)
        assertTrue("fail-fast: false" in sdkValidation)
    }

    @Test
    fun `SDK consumers import authenticated Runtime inputs`() {
        val ci = workflows.getValue("product-validation.yml")
        val sdkInputs = ci.substringAfter("\n  sdk-inputs:").substringBefore("\n  android:")
        assertTrue("uses: ./.github/actions/hydrated-evidence-cache" in sdkInputs)
        assertTrue("python3 -B -m ci.sdk_workflow" in sdkInputs)
        assertTrue("STATE_ARTIFACT_SHA256: ${'$'}{{ needs.product-resume.outputs.native_sdk_direct == 'true' && needs.product-resume.outputs.artifact_digest || needs.runtime-continuation.outputs.artifact_digest }}" in sdkInputs)
        assertTrue("--state-artifact-id \"${'$'}STATE_ARTIFACT_ID\" --state-artifact-sha256 \"${'$'}STATE_ARTIFACT_SHA256\"" in sdkInputs)
        assertTrue("--expected-build-key \"${'$'}AGGREGATE_KEY\"" in sdkInputs)
        assertTrue("--expected-metadata-receipt-sha256 \"${'$'}AGGREGATE_RECEIPT\"" in sdkInputs)
        assertTrue("--keyring \"${'$'}GITHUB_WORKSPACE/gradle/release/product-signing-keys.json\"" in sdkInputs)
        assertFalse("DESKTOP_CLASSIFIERS=" in ci)
    }

    @Test
    fun `elected SDK JavaScript validation owns strict binding parity`() {
        val strictTask = ":codex-agent-sdk:verifyJavaScriptTypeScriptBindingParity"
        val ci = workflows.getValue("product-validation.yml")
        assertFalse(strictTask in driver)
        val sdkJavaScript = ci.substringAfter("  sdk-javascript:").substringBefore("  merge-gate:")
        assertFalse(strictTask in sdkJavaScript)
        assertTrue("needs: [plan, runtime-continuation, sdk-plan, sdk-collect-1, sdk-collect-2]" in sdkJavaScript)
        assertTrue("job['outputs'].get('wave_failed') != 'false'" in sdkJavaScript)
        for (wave in 1..2) {
            val worker = ci.substringAfter("  sdk-workers-$wave:").substringBefore("  sdk-collect-$wave:")
            assertTrue("uses: ./.github/actions/sdk-javascript-worker" in worker)
            assertTrue("phase: ${'$'}{{ matrix.phase }}" in worker)
        }
        val workerAction = repository.resolve(".github/actions/sdk-javascript-worker/action.yml").readText()
        assertTrue("-m ci.sdk_workflow javascript" in workerAction)
        val productRoute = repository.resolve(
            "gradle/build-logic/src/main/kotlin/codexagent.sdk-product.gradle.kts",
        ).readText()
        assertTrue("Triple(\"sdk\", \"javascript\", \"validation\") ->" in productRoute)
        assertTrue("sdk.get().tasks.named(\"writeJavaScriptSdkValidationOutputManifest\")" in productRoute)
        val sdkTasks = repository.resolve(
            "gradle/build-logic/src/main/kotlin/codexagent.javascript-sdk.gradle.kts",
        ).readText()
        assertTrue("dependsOn(verifyImportedJavaScriptSdkCompatibility, verifyJavaScriptTypeScriptBindingParity)" in sdkTasks)
    }

    @Test
    fun `candidate downloads exact promoted lanes and never invokes desktop evidence`() {
        val candidate = workflows.getValue("release-candidate.yml")
        assertTrue("codex-agent-promoted-validation-${'$'}{{ needs.identity.outputs.candidate_commit }}" in candidate)
        assertTrue(
            "codex-agent-promoted-native-wrapper-packages-${'$'}{{ needs.identity.outputs.candidate_commit }}" in
                candidate,
        )
        assertTrue("codex-agent-promoted-${'$'}lane-${'$'}CANDIDATE_COMMIT" in candidate)
        assertTrue("java -jar \"${'$'}RELEASE_TOOL\" assemble-promoted-candidate" in candidate)
        assertFalse("./gradlew" in candidate)
        assertFalse("assemblePromotedCandidate" in candidate)
        assertFalse("uses: ./.github/workflows/desktop-runtime-evidence.yml" in candidate)
        assertFalse("recordJvmRuntime" in candidate)
    }
}
