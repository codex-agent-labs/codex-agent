import java.io.File
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue

internal object ReleaseWorkflowFixture {
    val repository = generateSequence(File(System.getProperty("user.dir")).canonicalFile) { it.parentFile }
        .first { it.resolve(".github/workflows/release-candidate.yml").isFile }
    val workflows = listOf(
        "ci.yml",
        "product-validation.yml",
        "promote.yml",
        "android-runtime-evidence.yml",
        "apple-runtime-evidence.yml",
        "desktop-runtime-evidence.yml",
        "runtime-toolchain-capture.yml",
        "release-candidate.yml",
        "publish.yml",
    ).associateWith { UploadRetryShape.collapse(repository.resolve(".github/workflows/$it").readText()) }
    val actions = listOf("run-ci-lane", "setup-kmp", "setup-msvc", "setup-sccache")
        .associateWith { UploadRetryShape.collapse(repository.resolve(".github/actions/$it/action.yml").readText()) }
}

/**
 * Collapses each retried artifact upload back to the single step it retries (ci/tests/upload_retry_shape.py).
 *
 * ci/tests/test_artifact_upload_retry.py proves every required upload is an attempt (continue-on-error), a
 * named wait, an identical retry and, when later steps read it, a resolve step that keeps the original id.
 * These contracts count and locate the upload itself, so they read workflows through [collapse], which
 * refuses any chain that is not exactly that shape.
 */
/** Same shapes as ci/tests/upload_retry_shape.py: a retried artifact upload or checkout collapses to its single step. */
internal object UploadRetryShape {
    const val WAIT = "name: Wait before retrying an artifact upload lost to the runner network"
    const val CHECKOUT_WAIT = "name: Wait before retrying a checkout lost to the runner network"
    private const val CHECKOUT = "uses: actions/checkout@"
    // Wait step name -> (the action the retry repeats, the generated attempt id).
    private val shapes = mapOf(
        WAIT to Pair("uses: actions/upload-artifact@", Regex("upload-artifact-[0-9]+")),
        CHECKOUT_WAIT to Pair(CHECKOUT, Regex("checkout-[0-9]+")),
    )

    private fun indent(line: String) = line.length - line.trimStart(' ').length

    private fun stepEnd(lines: List<String>, start: Int): Int {
        val dash = indent(lines[start])
        var end = start + 1
        while (end < lines.size) {
            val line = lines[end]
            if (line.isNotBlank() && (indent(line) < dash + 2 || (indent(line) == dash && line.trimStart().startsWith("- ")))) {
                break
            }
            end++
        }
        while (end > start + 1 && lines[end - 1].isBlank()) end--
        return end
    }

    fun collapse(text: String): String {
        val lines = text.split("\n")
        val out = mutableListOf<String>()
        var index = 0
        while (index < lines.size) {
            val line = lines[index]
            val shape = shapes.entries.firstOrNull { line.trimStart() == "- ${it.key}" }?.value
            if (shape == null) {
                out += line
                index++
                continue
            }
            val (uses, generated) = shape
            val dash = indent(line)
            val pad = " ".repeat(dash + 2)
            var start = out.size - 1
            while (!(out[start].trimStart().startsWith("- ") && indent(out[start]) == dash)) start--
            val attempt = out.subList(start, out.size).toList()
            val idLine = Regex("^ {$dash}(?:- |  )id: ")
            val first = attempt.first { idLine.containsMatchIn(it) }.substringAfter("id:").trim()
            val failed = "if: \${{ !cancelled() && steps.$first.outcome == 'failure' }}"
            val waitEnd = stepEnd(lines, index)
            check(lines[index + 1] == pad + failed) { "unexpected upload retry wait for $first" }
            val retryEnd = stepEnd(lines, waitEnd)
            check(lines[waitEnd + 1] == pad + failed && uses in lines.subList(waitEnd, retryEnd).joinToString("\n")) {
                "unexpected upload retry for $first"
            }
            var cursor = retryEnd
            var restored = attempt.filter { it != pad + "continue-on-error: true" }
            check(restored.size == attempt.size - 1) { "upload attempt $first does not continue on error exactly once" }
            if (generated.matches(first)) {
                check(restored[0] == " ".repeat(dash) + "- id: $first") { "generated upload id $first is not the first key" }
                restored = listOf(" ".repeat(dash) + "- " + restored[1].substring(dash + 2)) + restored.drop(2)
            } else if (uses == CHECKOUT) {
                error("checkout attempt id $first is not generated")
            } else {
                val original = first.replace(Regex("[-_]first$"), "")
                check(original != first) { "upload attempt id $first has no original id" }
                val firstId = Regex("id: ${Regex.escape(first)}$")
                restored = restored.map { it.replace(firstId, "id: $original") }
                val resolveEnd = stepEnd(lines, cursor)
                check(lines[cursor] == " ".repeat(dash) + "- id: $original" &&
                    "artifact-upload-retry: $original failed" in lines.subList(cursor, resolveEnd).joinToString("\n")) {
                    "upload $original has no resolve step"
                }
                cursor = resolveEnd
            }
            while (out.size > start) out.removeAt(out.size - 1)
            out += restored
            index = cursor
        }
        return out.joinToString("\n")
    }
}

class ReleaseWorkflowContractTest {
    private val repository = ReleaseWorkflowFixture.repository
    private val workflows = ReleaseWorkflowFixture.workflows
    private val actions = ReleaseWorkflowFixture.actions

    @Test
    fun `Runtime toolchain capture observes six producers without product work`() {
        val capture = workflows.getValue("runtime-toolchain-capture.yml")
        assertTrue("workflow_dispatch:" in capture)
        assertTrue("workflow_call:" in capture)
        assertEquals(2, capture.lineSequence().count {
            "test \"${'$'}GITHUB_EVENT_NAME\" = workflow_dispatch" in it
        })
        assertTrue("environment: product-attestation" in capture)
        assertEquals(2, capture.lineSequence().count {
            "test \"${'$'}GITHUB_REPOSITORY\" = codex-agent-labs/codex-agent" in it
        })
        assertEquals(2, capture.lineSequence().count { ".can_admins_bypass == false" in it })
        assertEquals(2, capture.lineSequence().count { "custom_branch_policies: true" in it })
        assertEquals(2, capture.lineSequence().count {
            ".total_count > 0 and (.branch_policies | length) == .total_count" in it
        })
        assertTrue("test \"${'$'}GITHUB_SHA\" = \"${'$'}VALIDATION_COMMIT\"" in capture)
        assertTrue("test \"${'$'}(git rev-parse 'HEAD^{tree}')\" = \"${'$'}VALIDATION_TREE\"" in capture)
        assertEquals(5, Regex("(?m)^          - profile: ").findAll(capture).count())
        assertEquals(5, Regex("(?m)^            role: ").findAll(capture).count())
        assertEquals(1, capture.lineSequence().count { "role: cross-builder" in it })
        assertEquals(4, capture.lineSequence().count { "role: builder" in it })
        assertEquals(1, capture.lineSequence().count { "--producer-role supervisor-builder" in it })
        assertTrue("fail-fast: false" in capture)
        assertEquals(2, capture.lineSequence().count { "ci.products.toolchain observe-producer" in it })
        assertTrue("assemble-profile" in capture)
        assertTrue("verify-capture" in capture)
        assertTrue("cache-read-only: \"true\"" in capture)
        assertTrue("needs: observe" in capture)
        assertTrue("find build/ci/toolchain-downloads -mindepth 1 -print" in capture)
        assertTrue("-eq 10" in capture)
        assertEquals(2, capture.lineSequence().count { "test ! -L \"${'$'}" in it })
        listOf("./gradlew", "ciProductPhase", "cargo ", "xcodebuild", "konanc ").forEach {
            assertFalse(it in capture, it)
        }
    }

    @Test
    fun `Kotlin simulator test action captures only its resolved metrics file`() {
        val iosRuntime = repository.resolve(
            "gradle/build-logic/src/main/kotlin/codexagent.ios-runtime.gradle.kts",
        ).readText()
        val taskMarker = "tasks.named<KotlinNativeTest>(\"iosSimulatorArm64Test\") {"
        assertTrue(taskMarker in iosRuntime)
        val simulatorTest = iosRuntime.substringAfter(taskMarker).substringBefore("\n}")
        assertTrue("val metricsFile = iosRuntimeMetrics.get().asFile" in simulatorTest)
        assertTrue("check(metricsFile.isFile)" in simulatorTest)
        assertFalse("notCompatibleWithConfigurationCache" in simulatorTest)
        assertTrue("org.gradle.configuration-cache=true" in repository.resolve("gradle.properties").readLines())
    }

    @Test
    fun `Swift authentication lane imports both frameworks and installs the pinned Rust toolchain`() {
        val swiftTests = workflows.getValue("apple-runtime-evidence.yml")
            .substringAfter("\n  swift-tests:")
            .substringBefore("\n\n  package:")
        assertTrue("needs: [select, framework-device, framework-simulator, swift-build]" in swiftTests)
        assertTrue("name: ${'$'}{{ needs.framework-device.outputs.artifact_name || 'upstream-artifact-missing' }}" in swiftTests)
        assertTrue("path: build/ci/device-framework" in swiftTests)
        assertTrue("name: ${'$'}{{ needs.framework-simulator.outputs.artifact_name || 'upstream-artifact-missing' }}" in swiftTests)
        assertTrue("path: build/ci/simulator-framework" in swiftTests)
        assertTrue("IOS_DEVICE_FRAMEWORK=" in swiftTests)
        assertTrue("IOS_SIMULATOR_FRAMEWORK=" in swiftTests)
        assertTrue("CODEX_AGENT_SWIFT_COMPILATION_DIRECTORY=" in swiftTests)
        assertTrue("rust-version: \"1.95.0\"" in swiftTests)
    }

    @Test
    fun `external actions are immutable and artifact transport is strict`() {
        val combined = (workflows.values + actions.values).joinToString("\n")
        val uses = combined.lineSequence().map { it.trim().removePrefix("- ") }
            .filter { it.startsWith("uses: ") && !it.startsWith("uses: ./") }
            .filterNot { "/.github/workflows/" in it }
            .toList()
        assertTrue(uses.isNotEmpty())
        val protectedActions = setOf(
            "uses: codex-agent-labs/codex-agent/.github/actions/resolve-product-publication@reuse-authority",
            "uses: codex-agent-labs/codex-agent/.github/actions/restore-reuse-qualification@reuse-authority",
        )
        assertEquals(protectedActions, uses.filter { it in protectedActions }.toSet())
        uses.filterNot { it in protectedActions }.forEach { use ->
            assertTrue(Regex("[0-9a-f]{40}").matches(use.substringAfter('@').substringBefore(' ')), use)
            assertTrue(" # " in use, use)
        }
        val checkouts = uses.count { it.startsWith("uses: actions/checkout@") }
        val uploads = uses.count { it.startsWith("uses: actions/upload-artifact@") }
        val optionalDiagnostics = Regex("(?m)^\\s+if-no-files-found: ignore$").findAll(combined).count()
        val warningDiagnostics = Regex("(?m)^\\s+if-no-files-found: warn$").findAll(combined).count()
        assertEquals(checkouts, Regex("(?m)^\\s+persist-credentials: false$").findAll(combined).count())
        assertEquals(
            uploads,
            Regex("(?m)^\\s+if-no-files-found: error$").findAll(combined).count() + optionalDiagnostics + warningDiagnostics,
        )
        assertEquals(5, optionalDiagnostics)
        assertTrue("name: codex-agent-swift-source-diagnostics-" in combined)
        assertEquals(12, warningDiagnostics)
        assertTrue("name: codex-agent-retained-native-source-diagnostics-" in combined)
        assertTrue("name: codex-agent-sdk-wave-9-outcomes-" in combined)
        assertTrue("name: sdk-android-apk-diagnostics-" in combined)
        val lane = actions.getValue("run-ci-lane")
        assertTrue("name: codex-agent-diagnostics-" in lane)
        assertTrue(lane.indexOf("PYTHONDONTWRITEBYTECODE=1") in 0 until lane.indexOf("python3 "))
        assertFalse(" && test -n " in combined)
        assertTrue("name: codex-agent-protected-candidate-diagnostics-" in workflows.getValue("release-candidate.yml"))
        val apkOverwrite = "overwrite: ${'$'}{{ !inputs.apkConsumer || github.run_attempt != '1' }}"
        val conditionalOverwrites = combined.lineSequence().count { it.trim() == apkOverwrite }
        assertEquals(1, conditionalOverwrites)
        assertTrue(apkOverwrite in workflows.getValue("android-runtime-evidence.yml"))
        // The first attempt must not replace a result; a repeat replaces only its own earlier upload.
        val repeatedOverwrite = "overwrite: ${'$'}{{ github.run_attempt != '1' }}"
        val repeatedOverwrites = combined.lineSequence().count { it.trim() == repeatedOverwrite }
        assertEquals(1, repeatedOverwrites)
        assertTrue(repeatedOverwrite in workflows.getValue("android-runtime-evidence.yml"))
        val runtimeToolingOverwrite = "overwrite: ${'$'}{{ inputs.tooling-purpose != 'runtime-package' }}"
        val runtimeToolingOverwrites = combined.lineSequence().count { it.trim() == runtimeToolingOverwrite }
        assertEquals(1, runtimeToolingOverwrites)
        assertTrue(runtimeToolingOverwrite in lane.substringAfter("\n    - id: upload_lane\n")
            .substringBefore("\n    - name:"))
        assertEquals(uploads, Regex("(?m)^\\s+overwrite: (?:true|false)$").findAll(combined).count() +
            conditionalOverwrites + repeatedOverwrites + runtimeToolingOverwrites)
    }

    @Test
    fun `merge validation is promoted on main without rebuilding it`() {
        val caller = workflows.getValue("ci.yml")
        val ci = workflows.getValue("product-validation.yml")
        val promote = workflows.getValue("promote.yml")
        assertTrue("pull_request:" in caller && "merge_group:" in caller)
        assertTrue("workflow_call:" in ci)
        assertTrue("  merge-gate:\n    name: CI / merge-gate\n" in ci)
        assertFalse(Regex("(?m)^  push:$").containsMatchIn(caller + ci))
        assertTrue("python3 ci/receipt.py aggregate" in ci)
        assertTrue("name: codex-agent-ci-validation-${'$'}{{ needs.plan.outputs.validation_tree }}" in ci)
        assertTrue("branches: [main]" in promote)
        assertTrue("python3 ci/promote.py discover" in promote)
        assertTrue("python3 ci/promote.py validate-lane" in promote)
        assertTrue("python3 ci/promote.py receipt" in promote)
        assertTrue("name: ${'$'}{{ matrix.promotedArtifactName }}" in promote)
        assertTrue("name: ${'$'}{{ needs.discover.outputs.promoted_aggregate }}" in promote)
        assertTrue("name: codex-agent-promoted-native-wrapper-packages-${'$'}{{ github.sha }}" in promote)
        assertFalse("\nconcurrency:\n" in promote)
        val android = workflows.getValue("android-runtime-evidence.yml")
        assertTrue("PR_REMOTE_FINAL:" in android)
        assertTrue("\"${'$'}GITHUB_EVENT_NAME\" = workflow_dispatch" in android)
        assertFalse("--test-targets=" in android)
        assertFalse("gcloud firebase test android run" in android)
        val firebase = ReleaseWorkflowFixture.repository
            .resolve(".github/actions/run-ci-lane/firebase_reconcile.py").readText()
        assertTrue("reconcile.py claim-or-recover" in android && "reconcile.py poll" in android)
        assertTrue("firebase-matrix-id.json" in android && "matrix-id.json" in firebase)
        assertTrue("ifGenerationMatch=0" in firebase && "require(self.insert(\"claim.json\", sealed)" in firebase)
        assertTrue("len(rows) == 1" in firebase && "testExecutionMatrixId" in firebase)
        assertTrue("matrix-[A-Za-z0-9_-]+" in firebase && "testTargets" !in firebase)
        assertTrue("HTTPSConnection(host, timeout=30)" in firebase)
        assertTrue("request(TESTING, self.api + \"/\" + mid)" in firebase)
        assertTrue("Authorization" in firebase && "Bearer" in firebase && "response.status == 200" in firebase)
        assertTrue("matrix_file.write_bytes(raw)" in firebase)
        assertTrue("results[\"googleCloudStorage\"] == self.body[\"resultStorage\"][\"googleCloudStorage\"]" in firebase)
        assertFalse("urllib.request" in firebase)
        assertTrue("gcloud storage cp \"${'$'}results_uri/**/*.xml\"" in android)
        assertFalse("mapfile -t result_uris" in android)
        assertTrue("environments/product-attestation" in android)
        assertFalse("urllib.request" in android)
        listOf("./gradlew", "setup-kmp", "setup-android", "cargo ", "xcodebuild", "firebase").forEach {
            assertFalse(it.lowercase() in promote.lowercase(), it)
        }
    }

    @Test
    fun `ordinary product and Android lanes gate on explicit lint and plan results`() {
        val ci = workflows.getValue("product-validation.yml")
        assertFalse("\n  product:\n" in ci)  // 9.5.1 retired the product job with its lanes
        // Implicit success() also covers skipped transitive ancestors such as
        // recovery-controls and dispatch-authorization, which skip in ordinary mode.
        // plan computes the event, remote-build and acceptance-only terms once for every product job.
        assertTrue(
            "\n      product_work_authorized: ${'$'}{{ steps.event-authorization.outputs.authorized == 'true' && " +
                "steps.impact.outputs.remote_build_authorized == 'true' && !inputs.fullReuseAcceptanceOnly }}\n" in ci,
        )
        val explicit = "needs.plan.outputs.product_work_authorized == 'true' && " +
            "(!inputs.runtimeRecoveryOnly && always() && !cancelled() && " +
            "needs.workflow-lint.result == 'success' && needs.plan.result == 'success' && "
        mapOf(
            "android" to listOf(
                "needs.plan.outputs.reviewed_android != 'true'",
                "needs.plan.outputs.lane_android == 'true'",
            ),
        ).forEach { (name, specific) ->
            val job = ci.substringAfter("\n  $name:\n").substringBefore("\n    runs-on:")
            val condition = job.substringAfter("    if: >-\n").substringBefore("\n    needs:").trim()
            assertTrue(condition.startsWith(explicit), name)
            assertFalse("||" in condition, name)
            assertTrue("\n    needs: [workflow-lint, plan]\n" in "$job\n", name)
            (
                listOf(
                    "!inputs.runtimeRecoveryOnly",
                    "inputs.sdkRecoveryOnly != true",
                    "needs.plan.outputs.validation_reused != 'true'",
                ) + specific
            ).forEach { assertTrue(it in condition, "$name: $it") }
        }
        val lint = ci.substringAfter("\n  workflow-lint:\n").substringBefore("\n  workflow-source-checks:\n")
        assertTrue("needs: [plan, recovery-controls, workflow-source-checks, workflow-build-logic]" in lint)
        assertTrue("test \"${'$'}SOURCE_RESULT\" = success" in lint)
    }

    @Test
    fun `full Android lane reuse does not suppress trusted evidence`() {
        val job = workflows.getValue("product-validation.yml")
            .substringAfter("\n  android-runtime-evidence:")
            .substringBefore("\n\n  retained-native-source:")
        assertTrue("needs.plan.outputs.validation_reused != 'true'" in job)
        assertTrue("needs.plan.outputs.android_evidence_required == 'true'" in job)
        assertFalse("needs.android.outputs.reused" in job)
        assertTrue("needs: [plan, android, android-sdk-apk]" in job)
        assertTrue("!inputs.sdkRecoveryOnly && needs.android.result == 'success'" in job)
        assertTrue("inputs.sdkRecoveryOnly && needs.android-sdk-apk.result == 'success'" in job)
    }

    @Test
    fun `contracts read every retried upload as the single step it retries`() {
        val raw = ReleaseWorkflowFixture.repository.resolve(".github/workflows/product-validation.yml").readText()
        assertTrue(UploadRetryShape.WAIT in raw)
        (workflows.values + actions.values).forEach { text ->
            assertFalse(UploadRetryShape.WAIT in text)
            assertFalse("artifact-upload-retry:" in text)
        }
    }

    @Test
    fun `promotion bootstrap skips work until the merge queue is enabled`() {
        val promote = workflows.getValue("promote.yml")
        val bootstrap = promote.substringAfter("\n  bootstrap:").substringBefore("\n\n  discover:")
        val discover = promote.substringAfter("\n  discover:").substringBefore("\n\n  lanes:")
        val aggregate = promote.substringAfter("\n  aggregate:")
        assertTrue("vars.CI_MERGE_QUEUE_ENABLED != 'true'" in bootstrap)
        assertTrue("GITHUB_STEP_SUMMARY" in bootstrap)
        assertFalse("ci/promote.py" in bootstrap || "uses:" in bootstrap)
        assertTrue("vars.CI_MERGE_QUEUE_ENABLED == 'true'" in discover)
        assertTrue("needs.discover.result == 'success'" in aggregate)
        listOf(
            "canonical-api.json", "canonical-coverage.json", "kotlin-parity.json",
            "java-parity.json", "javascript-typescript-parity.json", "swift-parity.json",
            "objective-c-parity.json", "c-abi-parity.json", "python-parity.json",
            "csharp-parity.json", "rust-parity.json", "cpp-parity.json", "dart-parity.json",
            "binding-obligations-m11.json",
        ).forEach { evidence ->
            assertEquals(1, aggregate.lineSequence().count {
                "build/promotion/source/$evidence" in it
            }, evidence)
        }
    }

    @Test
    fun `candidate resolves one exact promotion and assembles only promoted bytes`() {
        val candidate = workflows.getValue("release-candidate.yml")
        val resolver = candidate.substringAfter("Resolve the successful exact-commit promotion")
            .substringBefore("\n\n  stage-candidate:")
        assertTrue("--workflow=promote.yml" in resolver)
        assertTrue("--branch=main --event=push --commit=\"${'$'}CANDIDATE_COMMIT\" --status=success" in resolver)
        listOf(".path", ".event", ".head_branch", ".head_sha", ".head_repository.full_name", ".conclusion", ".run_attempt")
            .forEach { assertTrue(it in resolver, it) }
        assertTrue("name: codex-agent-promoted-validation-${'$'}{{ needs.identity.outputs.candidate_commit }}" in candidate)
        assertTrue(
            "name: codex-agent-promoted-native-wrapper-packages-${'$'}{{ needs.identity.outputs.candidate_commit }}" in
                candidate,
        )
        assertFalse("pattern: codex-agent-promoted-*" in candidate)
        assertFalse("promoted-inventories" in candidate)
        listOf(
            "contracts", "portable", "android", "node-js", "node-wasm",
            "desktop-macos-arm64", "desktop-macos-x64", "desktop-linux-arm64", "desktop-linux-x64",
            "desktop-windows-x64", "ios-native-tests", "ios-rust-device", "ios-rust-simulator",
            "ios-framework-device", "ios-framework-simulator", "ios-kotlin-tests", "ios-swift-build",
            "ios-swift-tests", "ios-package", "ios-privacy-metrics", "consumer-common", "consumer-android",
            "consumer-desktop", "consumer-ios-device", "consumer-ios-simulator", "consumer-node-js",
            "consumer-node-wasm",
        ).forEach { assertTrue(Regex("(?:^|\\s)${Regex.escape(it)}(?:\\s|$)").containsMatchIn(candidate), it) }
        assertTrue("artifact=\"codex-agent-promoted-${'$'}lane-${'$'}CANDIDATE_COMMIT\"" in candidate)
        assertTrue("codex-agent-promoted-consumer-${'$'}target-${'$'}CANDIDATE_COMMIT/payload/maven" in candidate)
        assertTrue("for target in common android desktop ios-device ios-simulator node-js node-wasm" in candidate)
        assertFalse(Regex("(?m)\\bcmp(?:\\s|$)").containsMatchIn(candidate))
        assertEquals(1, candidate.lineSequence().count {
            "java -jar \"${'$'}RELEASE_TOOL\" assemble-promoted-candidate" in it
        })
        val stageMaven = candidate.substringAfter(
            "java -jar \"${'$'}RELEASE_TOOL\" stage-promoted-maven",
        ).substringBefore("mkdir -p \"${'$'}RUNNER_TEMP/gnupg\"")
        val assemble = candidate.substringAfter(
            "java -jar \"${'$'}RELEASE_TOOL\" assemble-promoted-candidate",
        ).substringBefore("Record the immutable candidate identity")
        val versionFlags = mapOf(
            "contract" to "--contract-version \"${'$'}(cat gradle/release/versions/contract.txt)\"",
            "runtime" to "--runtime-version \"${'$'}(cat gradle/release/versions/runtime.txt)\"",
            "sdk" to "--sdk-version \"${'$'}(cat gradle/release/versions/sdk.txt)\"",
        )
        versionFlags.forEach { (product, flag) ->
            assertEquals(1, stageMaven.lineSequence().count { flag in it }, "stage $product version")
            assertEquals(1, assemble.lineSequence().count { flag in it }, "assemble $product version")
        }
        assertFalse(Regex("(?m)^\\s+--version(?:\\s|$)").containsMatchIn(stageMaven + assemble))
        val publish = workflows.getValue("publish.yml")
        val verifyCandidate = publish.substringAfter(
            "java -jar \"${'$'}RELEASE_TOOL\" verify-candidate",
        ).substringBefore("Prepare or recover every exact Central deployment")
        versionFlags.forEach { (product, flag) ->
            assertEquals(1, verifyCandidate.lineSequence().count { flag in it }, "verify $product version")
        }
        assertFalse(Regex("(?m)^\\s+--version(?:\\s|$)").containsMatchIn(verifyCandidate))
        val rootRelease = repository.resolve(
            "gradle/build-logic/src/main/kotlin/codexagent.root-release.gradle.kts",
        ).readText()
        mapOf(
            "candidateContractVersion.set(contractVersion)" to "Contract",
            "candidateRuntimeVersion.set(runtimeProductVersion)" to "Runtime",
            "candidateSdkVersion.set(sdkProductVersion)" to "SDK",
        ).forEach { (wiring, product) ->
            assertEquals(2, Regex(Regex.escape(wiring)).findAll(rootRelease).count(), "$product release wiring")
        }
        assertEquals(1, Regex("(?m)^    environment: release-candidate$").findAll(candidate).count())
        assertTrue("name: codex-agent-candidate-identity-${'$'}{{ github.run_attempt }}" in candidate)
        assertTrue("name: codex-agent-protected-candidate-${'$'}{{ github.run_attempt }}" in candidate)
        assertFalse("uses: ./.github/actions/setup-kmp" in candidate)
    }

    @Test
    fun `candidate validates trust before checking out repository code`() {
        val candidate = workflows.getValue("release-candidate.yml")
        val validation = candidate.indexOf("Validate the protected candidate ref before checkout")
        val checkout = candidate.indexOf("uses: actions/checkout@")
        val ancestry = candidate.indexOf("Bind the candidate tag to an immutable commit on main")
        assertTrue(validation in 0 until checkout)
        assertTrue(checkout < ancestry)
        assertTrue("GITHUB_REF_PROTECTED" in candidate)
        assertTrue("release_version=\"${'$'}{BASH_REMATCH[1]}\"" in candidate)
        assertTrue("[[ \"${'$'}release_version\" =~ ^0\\.[0-7]\\.[0-9]+${'$'} ]]" in candidate)
        assertTrue("git merge-base --is-ancestor \"${'$'}candidate_commit\" origin/main" in candidate)
        assertTrue("git rev-parse \"${'$'}candidate_commit^{tree}\"" in candidate)
    }

    @Test
    fun `candidate and publication task graph has no source build path`() {
        val candidate = workflows.getValue("release-candidate.yml")
        val publish = workflows.getValue("publish.yml")
        assertFalse("./gradlew" in candidate || "./gradlew" in publish)
        listOf("stage-promoted-maven", "assemble-promoted-candidate").forEach {
            assertEquals(1, candidate.lineSequence().count { line ->
                "java -jar \"${'$'}RELEASE_TOOL\" $it" in line
            }, it)
        }
        listOf("verify-candidate", "central-prepare", "central-await", "central-release").forEach {
            assertEquals(1, publish.lineSequence().count { line ->
                "java -jar \"${'$'}RELEASE_TOOL\" $it" in line
            }, it)
        }
        val release = "$candidate\n$publish"
        listOf(
            "assemble" + "ProtectedCandidate", "stageCentral" + "Repository", "verifyStagedKmpConsumer",
            "compileKotlin", "linkDebug", "assembleDebug", "setup-kmp", "setup-android",
            "cargo ", "xcodebuild", "firebase",
        ).forEach { assertFalse(it.lowercase() in release.lowercase(), it) }
        assertTrue("swift package --package-path" in publish && " resolve" in publish)
        assertFalse("swift build" in publish || "swift test" in publish)
    }

    @Test
    fun `candidate transports and revalidates semantic runtime evidence`() {
        val assembler = repository.resolve(
            "gradle/build-logic/src/main/kotlin/PromotedCandidateTasks.kt",
        ).readText()
        val verifier = repository.resolve(
            "gradle/build-logic/src/main/kotlin/CandidatePayloadTasks.kt",
        ).readText()
        listOf(
            "runtime-evidence", "jvm-runtime-evidence", "node-runtime-evidence",
            "node-wasm-runtime-evidence", "firebase-runtime-evidence",
        ).forEach {
            assertTrue(
                "one(\"$it\")" in assembler || "files(\"$it\")" in assembler || "desktop(\"$it\")" in assembler,
                it,
            )
        }
        assertTrue("lane.runtimeProducerCommit()" in assembler)
        assertTrue("files(\"transport-provenance\")" in assembler)
        assertTrue("source.releaseString(\"validationCommit\")" in assembler)
        listOf(
            "validateDesktopRuntimeEvidence", "validateJvmRuntimeEvidence", "validateNodeRuntimeEvidence",
            "verifyCandidateFirebaseAndroidEvidence", "verifyCandidateCentralAndroidRuntimeBinding",
            "extractCandidateDesktopClassifiers", "validateIosRuntimeMetrics", "verifyAppleArtifactBudgets",
            "codex-agent-ios-rust-slice-v2", "codex-agent-ios-native-tests-v2", "promoted-swift-package-v1",
        ).forEach { assertTrue(it in verifier, it) }
        listOf(
            "native-test-proof", "rust-proof", "ios-package-metrics-input", "runtime-metrics-evidence",
        ).forEach { assertTrue("one(\"$it\")" in assembler, it) }
        assertFalse("plan.releaseBoolean(\"full\")" in verifier)
    }

    @Test
    fun `full reuse and carried runtime evidence retain the origin producer commit`() {
        val lane = "desktop-linux-x64"
        val origin = "1".repeat(40)
        val reissued = "2".repeat(40)
        val current = "3".repeat(40)
        val provenance = kotlin.io.path.createTempDirectory("transport-provenance-").toFile()
            .resolve("transport-provenance.json")
        try {
            provenance.writeText(
                """{
                    |  "schemaVersion": 1,
                    |  "source": {
                    |    "event": "merge_group", "runId": 22, "runAttempt": 2, "pullRequest": 7,
                    |    "validationCommit": "$reissued", "validationTree": "${"4".repeat(40)}",
                    |    "artifactName": "codex-agent-ci-$lane-${"4".repeat(40)}"
                    |  },
                    |  "sourceTransportArtifactName": "codex-agent-promoted-$lane-$reissued",
                    |  "previous": {
                    |    "schemaVersion": 1,
                    |    "source": {
                    |      "event": "pull_request", "runId": 11, "runAttempt": 1, "pullRequest": 7,
                    |      "validationCommit": "$origin", "validationTree": "${"5".repeat(40)}",
                    |      "artifactName": "codex-agent-ci-$lane-${"5".repeat(40)}"
                    |    },
                    |    "sourceTransportArtifactName": "codex-agent-ci-$lane-${"5".repeat(40)}",
                    |    "previous": null
                    |  }
                    |}
                    |""".trimMargin(),
            )
            assertEquals(origin, resolveRuntimeProducerCommit(current, provenance, lane))
            assertEquals(
                TransportProducerIdentity(origin, "5".repeat(40)),
                resolveTransportProducerIdentity(current, "6".repeat(40), provenance, lane),
            )
            assertEquals(current, resolveRuntimeProducerCommit(current, null, lane))
        } finally {
            provenance.parentFile.deleteRecursively()
        }
    }

    @Test
    fun `target consumers stage only their target publications`() {
        val plugin = repository.resolve(
            "gradle/build-logic/src/main/kotlin/codexagent.root-release.gradle.kts",
        ).readText()
        val targetTasks = plugin.substringAfter("val stagedConsumerTasks =")
            .substringBefore("val cleanKmpConsumerResult =")
        assertTrue("dependsOn(inventoryTask)" in targetTasks)
        assertTrue("if (!importedMavenRepository.isPresent)" in targetTasks)
        assertTrue("dependsOn(stagedConsumerPublicationTasks.getValue(target))" in targetTasks)
        assertTrue("maven-inventory-${'$'}target.json" in targetTasks)
        assertTrue("root.dir(\"payload/maven\")" in plugin)
        assertFalse("Maven" + "Relocation" in plugin)
        assertTrue(
            "fun rootPublicationTask(publication: String, target: String) =" in plugin &&
                "\":publish${'$'}{publication}PublicationTo${'$'}{stagedConsumerRepositoryNames.getValue(target)}Repository\"" in
                plugin,
        )
        val publicationTasks = plugin.substringAfter("val stagedConsumerPublicationTasks = mapOf(")
            .substringBefore("\n)\nval stagedConsumerGroupId")
        val commonPublications = publicationTasks.substringAfter("\"common\" to listOf(")
            .substringBefore("\n    ),")
        assertTrue("publicationTask(\"codex-agent-core\", \"KotlinMultiplatform\", \"common\")" in commonPublications)
        assertTrue("publicationTask(\"codex-agent-core\", \"Jvm\", \"common\")" in commonPublications)
        assertTrue("publicationTask(\"codex-agent-sdk\", \"KotlinMultiplatform\", \"common\")" in commonPublications)
        assertTrue("publicationTask(\"codex-agent-sdk\", \"Jvm\", \"common\")" in commonPublications)
        assertTrue("rootPublicationTask(\"Maven\", \"common\")" in commonPublications)
        assertEquals(1, Regex("rootPublicationTask\\(\"Maven\", \"common\"\\)").findAll(plugin).count())
        assertFalse("rootPublicationTask(\"Maven\"" in publicationTasks.substringAfter("\"android\" to listOf("))
        assertFalse("allPublicationTask" in commonPublications)
        listOf(
            "verifyStagedKmpConsumerCommon", "verifyStagedKmpConsumerAndroid",
            "verifyStagedKmpConsumerDesktop", "verifyStagedKmpConsumerIosDevice",
            "verifyStagedKmpConsumerIosSimulator", "verifyStagedKmpConsumerNodeJs",
            "verifyStagedKmpConsumerNodeWasm",
        ).forEach { assertTrue(it in targetTasks, it) }
        listOf(
            "prepare" + "ProtectedCandidate",
            "assemble" + "ProtectedCandidate",
            "stageCentral" + "Repository",
            "verifyCentral" + "Staging",
            "packageCentral" + "Bundle",
            "generateCandidate" + "Manifest",
            "stage" + "Protected",
        ).forEach { assertFalse(it in plugin, it) }
        assertFalse("AggregateStagedKmpConsumerTask" in plugin)
        val promoted = plugin.substringAfter(
            "tasks.register<AssemblePromotedCandidateTask>(\"assemblePromotedCandidate\")",
        ).substringBefore("tasks.register<VerifyPublicationReadinessTask>")
        assertFalse("dependsOn(" in promoted)
    }

    @Test
    fun `consumer repository inventories are configuration cache safe`() {
        val plugin = repository.resolve(
            "gradle/build-logic/src/main/kotlin/codexagent.root-release.gradle.kts",
        ).readText()
        val registration = plugin.substringAfter("val stagedConsumerGroupId =")
            .substringBefore("tasks.register<VerifyStagedKmpConsumerTask>")
        val action = registration.substringAfter("doLast {")
        assertTrue("inputs.property(\"repositoryPath\", repository.map" in registration)
        assertTrue("inputs.property(\"groupId\", stagedConsumerGroupId)" in registration)
        assertTrue("inputs.property(\"contractVersion\", stagedConsumerContractVersion)" in registration)
        assertTrue("inputs.property(\"runtimeVersion\", stagedConsumerRuntimeVersion)" in registration)
        assertTrue("inputs.property(\"sdkVersion\", stagedConsumerSdkVersion)" in registration)
        assertFalse("inputs.property(\"version\"" in registration)
        assertTrue("inputs.property(\"target\", target)" in registration)
        assertFalse("project." in action)
        assertFalse("repository.get()" in action)
        assertFalse("targetInventory.get()" in action)
        assertTrue("outputs.files.singleFile.atomicWriteJson" in action)
    }

    @Test
    fun `publication revalidates exact candidate bytes before protected mutation`() {
        val publish = workflows.getValue("publish.yml")
        val core = publish.substringAfter("\n  publish-core:").substringBefore("\n  swift-resolution:")
        val candidateSchema = Regex("PROMOTED_CANDIDATE_SCHEMA = (\\d+)").find(
            repository.resolve("gradle/build-logic/src/main/kotlin/PromotedCandidateTasks.kt").readText(),
        )!!.groupValues[1]
        assertTrue("github.event.workflow_run.conclusion == 'success'" in core)
        assertTrue("github.event.workflow_run.head_repository.full_name == github.repository" in core)
        assertTrue("environment: release-publication" in core)
        assertTrue(".schemaVersion == $candidateSchema and" in core)
        assertTrue("test \"${'$'}(git rev-parse 'HEAD^{tree}')\" = \"${'$'}candidate_tree\"" in core)
        val verification = core.indexOf("Revalidate every transported candidate byte and policy")
        val central = core.indexOf("Prepare or recover every exact Central deployment")
        val github = core.indexOf("Create or reuse the exact GitHub release after Central")
        assertTrue(verification in 0 until central && central < github)
        assertFalse("gh release download" in publish)
        assertEquals(1, Regex("(?m)^    environment: release-publication$").findAll(publish).count())
    }

    @Test
    fun `published release assets are checked through official API digests`() {
        val publish = workflows.getValue("publish.yml")
        listOf(
            "${'$'}SWIFT_ASSET|${'$'}PAYLOAD/${'$'}SWIFT_ASSET",
            "${'$'}SWIFT_ASSET.sha256|${'$'}PAYLOAD/${'$'}SWIFT_ASSET.sha256",
            "${'$'}SBOM_ASSET|${'$'}PAYLOAD/${'$'}SBOM_ASSET",
            "candidate-manifest.json|${'$'}PAYLOAD/candidate-manifest.json",
            "central-deployment.json|${'$'}RECORD",
        ).forEach { asset -> assertTrue(asset in publish, asset) }
        assertTrue("release_json=${'$'}(gh api" in publish)
        assertTrue("NATIVE_WRAPPER_ASSETS: ${'$'}{{ steps.candidate.outputs.nativeWrapperAssets }}" in publish)
        assertTrue("\"${'$'}PAYLOAD/candidate-manifest.json\" \"${'$'}{native_paths[@]}\"" in publish)
        assertTrue("5 + ${'$'}{#native_assets[@]}" in publish)
        assertTrue("test \"${'$'}asset_count\" -eq 1" in publish)
        assertTrue("test \"${'$'}api_digest\" = \"${'$'}expected_digest\"" in publish)
    }

    @Test
    fun `release workflows stay bounded and have one publication path`() {
        val candidate = workflows.getValue("release-candidate.yml")
        val publish = workflows.getValue("publish.yml")
        assertEquals(1, Regex("central-prepare").findAll(publish).count())
        assertEquals(1, Regex("central-release").findAll(publish).count())
        assertEquals(3, Regex("mapfile -t bundles").findAll(publish).count())
        assertEquals(3, publish.lineSequence().count { "test \"${'$'}{#bundles[@]}\" -eq 3" in it })
        assertEquals(3, Regex("for bundle in").findAll(publish).count())
        assertTrue("jq -s '.' \"${'$'}{records[@]}\" > \"${'$'}RECORD\"" in publish)
        assertEquals(
            "self-hosted-runner:\n  labels:\n    - android\n",
            repository.resolve(".github/actionlint.yaml").readText(),
        )
    }
}
