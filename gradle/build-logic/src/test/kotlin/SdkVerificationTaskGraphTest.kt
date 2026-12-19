import java.io.File
import kotlin.io.path.createTempDirectory
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue
import org.gradle.testkit.runner.GradleRunner
import org.gradle.testkit.runner.TaskOutcome

class SdkVerificationTaskGraphTest {
    private val cachedGradleUserHome = System.getenv("GRADLE_USER_HOME")
        ?: File(System.getProperty("user.home"), ".gradle").path

    @Test
    fun `imported native and final parity select no product tasks`() {
        val repository = generateSequence(File(System.getProperty("user.dir")).canonicalFile) { it.parentFile }
            .first { it.resolve("settings.gradle.kts").isFile && it.resolve("codex-agent-core").isDirectory }
        val work = createTempDirectory("imported-native-parity-graph-").toFile()
        try {
            val process = ProcessBuilder("python3", "-c", """
                import json, sys
                from pathlib import Path
                from ci.sdk_workflow import IMPORTED_NATIVE_PARITY_INIT
                root = Path(sys.argv[1])
                (root / 'native.init.gradle').write_text(IMPORTED_NATIVE_PARITY_INIT)
                fields = ('bootstrap', 'claims', 'capability', 'packageStage', 'packageReceipt',
                          'validationStages', 'validationReceipts', 'runtime', 'request', 'sdks', 'output')
                config = {name: str(root / name) for name in ('api', 'coverage', 'cabiOutput', 'finalEvidence', 'finalOutput')}
                config['native'] = {language: {name: str(root / language / name) for name in fields}
                                    for language in ('python', 'csharp', 'rust', 'cpp', 'dart')}
                config['nonNative'] = {language: str(root / (language + '-parity.json'))
                                       for language in ('kotlin', 'java', 'javascript-typescript', 'swift', 'objective-c')}
                (root / 'native.json').write_text(json.dumps(config))
            """.trimIndent(), work.path).directory(repository).redirectError(ProcessBuilder.Redirect.INHERIT).start()
            assertEquals(0, process.waitFor())
            val requested = listOf("Python", "CSharp", "Rust", "Cpp", "Dart")
                .map { ":codex-agent-sdk:verify${it}BindingParity" } +
                listOf(":verifyImportedCAbiBindingParity", ":verifyImportedSdkBindingParity")
            val result = GradleRunner.create().withProjectDir(repository).withArguments(requested + listOf(
                "--init-script", work.resolve("native.init.gradle").path,
                "-DcodexAgent.importedNativeParityInputs=${work.resolve("native.json")}",
                "--dry-run", "--offline", "--no-configuration-cache", "--console=plain",
                "--gradle-user-home", cachedGradleUserHome,
            )).build()
            val selected = Regex("(?m)^(:[^ ]+) SKIPPED$").findAll(result.output)
                .map { it.groupValues[1] }.toList()
            assertEquals(requested.toSet(), selected.toSet(), result.output)
            assertEquals(requested.size, selected.size, result.output)
        } finally {
            work.deleteRecursively()
        }
    }

    @Test
    fun `imported Java parity runs fresh consumer tasks without product producers`() {
        val repository = generateSequence(File(System.getProperty("user.dir")).canonicalFile) { it.parentFile }
            .first { it.resolve("settings.gradle.kts").isFile && it.resolve("codex-agent-core").isDirectory }
        val work = createTempDirectory("imported-java-parity-graph-").toFile()
        try {
            val process = ProcessBuilder("python3", "-c",
                "from ci.sdk_workflow import IMPORTED_JAVA_PARITY_INIT; print(IMPORTED_JAVA_PARITY_INIT, end='')")
                .directory(repository).redirectError(ProcessBuilder.Redirect.INHERIT).start()
            val script = work.resolve("parity.init.gradle").apply {
                writeText(process.inputStream.bufferedReader().readText())
            }
            assertEquals(0, process.waitFor())
            val result = GradleRunner.create().withProjectDir(repository).withArguments(
                ":codex-agent-core:verifyJavaBindingParity", "--init-script", script.path,
                "-DcodexAgent.importedJavaParityInputs=${work.resolve("originals")}",
                "-DcodexAgent.importedJavaParityOutput=${work.resolve("new-evidence/java-parity.json")}",
                "--dry-run", "--offline", "--no-configuration-cache", "--console=plain",
                "--gradle-user-home", cachedGradleUserHome,
            ).build()
            val selected = Regex("(?m)^(:[^ ]+) SKIPPED$").findAll(result.output)
                .map { it.groupValues[1] }.toList()
            assertEquals(listOf(
                ":codex-agent-core:compileImportedJavaParityTests",
                ":codex-agent-core:runImportedJavaParityTests",
                ":codex-agent-core:verifyJavaBindingParity",
            ), selected, result.output)
        } finally {
            work.deleteRecursively()
        }
    }

    @Test
    fun `unauthenticated SDK binary producers are absent and canonical entry fails before Core tasks`() {
        val repository = generateSequence(File(System.getProperty("user.dir")).canonicalFile) { it.parentFile }
            .first { it.resolve("settings.gradle.kts").isFile && it.resolve("codex-agent-core").isDirectory }
        val direct = GradleRunner.create()
            .withProjectDir(repository)
            .withArguments(
                "writeSdkCoreBinaryOutputManifest", "--dry-run", "--offline",
                "-Pkotlin.daemon.jvmargs=-Xmx2g",
                "--gradle-user-home", cachedGradleUserHome,
                "--no-configuration-cache", "--console=plain",
            )
            .buildAndFail()
        assertTrue("Task 'writeSdkCoreBinaryOutputManifest' not found" in direct.output, direct.output)
        assertFalse(Regex("(?m)^:codex-agent-core:").containsMatchIn(direct.output), direct.output)

        val forged = GradleRunner.create()
            .withProjectDir(repository)
            .withArguments(
                "writeSdkCoreBinaryOutputManifest",
                "-Pkotlin.daemon.jvmargs=-Xmx2g",
                "--gradle-user-home", cachedGradleUserHome,
                "-PcodexAgent.authenticatedContractVersion=0.2.0",
                "-PcodexAgent.authenticatedSdkComponent=sdk-core",
                "--dry-run", "--offline", "--no-configuration-cache", "--console=plain",
            )
            .buildAndFail()
        assertTrue("is reserved for verified settings state" in forged.output, forged.output)
        assertFalse(Regex("(?m)^:codex-agent-core:").containsMatchIn(forged.output), forged.output)

        val canonical = GradleRunner.create()
            .withProjectDir(repository)
            .withArguments(
                "ciProductPhase", "-PcodexAgent.product=sdk", "-PcodexAgent.component=sdk-core",
                "-Pkotlin.daemon.jvmargs=-Xmx2g",
                "--gradle-user-home", cachedGradleUserHome,
                "-PcodexAgent.phase=binary", "--dry-run", "--offline",
                "--no-configuration-cache", "--console=plain",
            )
            .buildAndFail()
        assertTrue("Missing mandatory explicit -P project property: codexAgent.contractPayload" in canonical.output)
        assertFalse(Regex("(?m)^:codex-agent-core:").containsMatchIn(canonical.output), canonical.output)
    }

    @Test
    fun `root checkout configures no Desktop Runtime project or task`() {
        val repository = generateSequence(File(System.getProperty("user.dir")).canonicalFile) { it.parentFile }
            .first { it.resolve("settings.gradle.kts").isFile && it.resolve("codex-agent-core").isDirectory }
        val initScript = createTempDirectory("root-project-task-graph").toFile().resolve("graph.gradle")
        try {
            initScript.writeText(
                """
                gradle.projectsEvaluated {
                    println("CODEX_AGENT_PROJECT_GRAPH=" + gradle.rootProject.allprojects*.path.sort().join(","))
                    println("CODEX_AGENT_TASK_GRAPH=" + gradle.rootProject.allprojects.collectMany {
                        project -> project.tasks.names.collect { name ->
                            project.path == ":" ? ":" + name : project.path + ":" + name
                        }
                    }.sort().join(","))
                }
                """.trimIndent() + "\n",
            )
            val result = GradleRunner.create()
                .withProjectDir(repository)
                .withArguments(
                    "help",
                    "-Pkotlin.daemon.jvmargs=-Xmx2g",
                    "--gradle-user-home", cachedGradleUserHome,
                    "--init-script", initScript.absolutePath,
                    "--offline",
                    "--no-configuration-cache",
                    "--console=plain",
                )
                .build()
            val projects = result.output.lineSequence().single {
                it.startsWith("CODEX_AGENT_PROJECT_GRAPH=") && ":codex-agent-core" in it
            }
            val tasks = result.output.lineSequence().single {
                it.startsWith("CODEX_AGENT_TASK_GRAPH=") && ":verifyRepository" in it
            }
            assertTrue(":codex-agent-core" in projects, projects)
            assertTrue(":verifyRepository" in tasks, tasks)
            assertFalse(":codex-agent-runtime-desktop" in projects, projects)
            assertFalse(":codex-agent-runtime-desktop:" in tasks, tasks)
        } finally {
            initScript.parentFile.deleteRecursively()
        }
    }

    @Test
    fun `missing imported evidence deletes stale success before input validation fails`() {
        withFixture { root, report ->
            report.parentFile.mkdirs()
            report.writeText("stale passed report\n")

            val result = runner(root, "verifySdk").buildAndFail()

            assertEquals(
                TaskOutcome.SUCCESS,
                result.task(":invalidateImportedSdkBindingParityOutput")?.outcome,
                result.output,
            )
            assertEquals(TaskOutcome.FAILED, result.task(":verifyImportedSdkBindingParity")?.outcome)
            assertFalse(report.exists())
            assertTrue("evidenceDirectory" in result.output)
        }
    }

    @Test
    fun `failed imported evidence suppresses SDK gates across continue cache reuse and abbreviation`() {
        withFixture { root, report ->
            report.parentFile.mkdirs()
            report.writeText("stale passed report\n")

            val primed = runner(root, "verifySdk").buildAndFail()
            assertEquals(TaskOutcome.FAILED, primed.task(":verifyImportedSdkBindingParity")?.outcome)
            assertFalse(report.exists())
            report.writeText("stale passed report\n")

            val reused = runner(root, "verifySdk", "--continue", "--parallel").buildAndFail()
            assertTrue("Reusing configuration cache." in reused.output, reused.output)
            assertEquals(
                TaskOutcome.SUCCESS,
                reused.task(":invalidateImportedSdkBindingParityOutput")?.outcome,
            )
            assertEquals(TaskOutcome.FAILED, reused.task(":verifyImportedSdkBindingParity")?.outcome)
            for (task in listOf(
                "verifySdkFacadePublicationMetadata",
                "verifySdkFacadeConsumers",
                "verifySdk",
            )) {
                assertFalse(reused.task(":$task")?.outcome == TaskOutcome.SUCCESS, task)
            }
            assertFalse(report.exists())
            report.writeText("stale passed report\n")

            val abbreviated = runner(root, "vS", "--continue").buildAndFail()
            assertEquals(
                TaskOutcome.SUCCESS,
                abbreviated.task(":invalidateImportedSdkBindingParityOutput")?.outcome,
            )
            assertEquals(TaskOutcome.FAILED, abbreviated.task(":verifyImportedSdkBindingParity")?.outcome)
            assertFalse(report.exists())
        }
    }

    @Test
    fun `production wiring requires imported evidence and runs it before SDK consumers`() {
        val source = File("src/main/kotlin/codexagent.root-release.gradle.kts").readText()
        val wiring = source.substringAfter("val importedSdkBindingEvidence =")
            .substringBefore("fun publicationTask")

        assertTrue("providers.gradleProperty(SDK_BINDING_EVIDENCE_DIRECTORY_PROPERTY)" in wiring)
        assertTrue("providers.gradleProperty(SDK_CANONICAL_API_REPORT_PROPERTY)" in wiring)
        assertTrue("providers.gradleProperty(SDK_CANONICAL_COVERAGE_RECEIPT_PROPERTY)" in wiring)
        assertTrue("sdkFacadeProject.tasks.register<Delete>(" in wiring)
        assertTrue("\"invalidateImportedSdkBindingParityOutput\"" in wiring)
        assertTrue("rootProject.tasks.matching { it.name == \"prepareContractInputs\" }" in wiring)
        assertTrue("mustRunAfter(invalidateImportedSdkBindingParityOutput)" in wiring)
        assertTrue("dependsOn(invalidateImportedSdkBindingParityOutput)" in wiring)
        assertFalse("\":codex-agent-core:verifyCrossLanguageApiCoverage\"" in wiring)
        assertTrue("canonicalApiReport.set(" in wiring)
        assertTrue("canonicalCoverageReceipt.set(" in wiring)
        assertTrue(
            "verifySdkFacadePublicationMetadata.configure { dependsOn(verifySdkBindingParity) }" in
                wiring,
        )
        assertTrue(
            "verifySdkFacadeConsumers.configure { dependsOn(verifySdkBindingParity) }" in wiring,
        )
        assertFalse("gradle.startParameter" in wiring)
        assertFalse("SDK verification rejects --continue" in wiring)

        val forbiddenProductEdges = listOf(
            "codex-agent-core",
            "codex-agent-runtime",
            "verifySdkFacade",
            "publish",
            "compile",
            "ciProductPhase",
        )
        val importedParity = wiring.substringAfter("val verifyImportedSdkBindingParity =")
            .substringBefore("val verifySdkBindingParity =")
        assertEquals(1, Regex("dependsOn\\(").findAll(importedParity).count())
        assertTrue("dependsOn(invalidateImportedSdkBindingParityOutput)" in importedParity)
        assertFalse("dependsOn(invalidateImportedSdkBindingParityOutput," in importedParity)
        for (forbidden in forbiddenProductEdges) {
            assertFalse(forbidden in importedParity, "Imported parity selects a product owner: $forbidden")
        }
        val parityOnly = wiring.substringAfter("val verifySdkBindingParity =")
            .substringBefore("verifySdkFacadePublicationMetadata.configure")
        assertEquals(1, Regex("dependsOn\\(").findAll(parityOnly).count())
        assertTrue("dependsOn(verifyImportedSdkBindingParity)" in parityOnly)
        for (forbidden in forbiddenProductEdges) {
            assertFalse(forbidden in parityOnly, "Parity-only gate selects a product owner: $forbidden")
        }

        val verifySdk = wiring.substringAfter("tasks.register(\"verifySdk\")")
        assertTrue("verifySdkBindingParity" in verifySdk)
        assertTrue("verifySdkFacadePublicationMetadata" in verifySdk)
        assertTrue("verifySdkFacadeConsumers" in verifySdk)

        for (optional in listOf("onlyIf", ".orElse(", ".orNull", ".isPresent", "no-op", "noop")) {
            assertFalse(optional in wiring, optional)
        }
    }

    @Test
    fun `SDK owns Java parity while Contract verification has no downstream language edge`() {
        val sdkSource = File("src/main/kotlin/codexagent.root-release.gradle.kts").readText()
        val contractSource = File("src/main/kotlin/codexagent.core-verification.gradle.kts").readText()

        listOf(
            "project(\":codex-agent-core\")",
            "project(\":codex-agent-sdk\")",
            "\"invalidateJavaBindingParityOutput\"",
            "sdkFacadeProject.tasks.register<Delete>(",
            "sdkCoreProject.tasks.register<VerifyJavaBindingParityTask>(\"verifyJavaBindingParity\")",
            "reports/cross-language-api/bindings/java-parity.json",
            ":codex-agent-core:verifyCrossLanguageApiCoverage",
            ":codex-agent-core:jvmJar",
            ":codex-agent-core:bundleAndroidMainAar",
            "codexAgent.desktopRuntimeJvmJar",
            ":codex-agent-runtime-android:bundleReleaseAar",
        ).forEach { contract ->
            assertTrue(contract in sdkSource, "Missing SDK-owned Java contract: $contract")
        }
        assertFalse(":codex-agent-runtime-desktop:jvmJar" in sdkSource)
        assertFalse("codex-agent-runtime-desktop/build/libs" in sdkSource)
        listOf(
            "VerifyJavaBindingParityTask",
            "verifyJavaBindingParity",
            "java-parity.json",
            "codex-agent-runtime-desktop",
            "codex-agent-runtime-android",
            "verifyJavaScriptTypeScriptBindingParity",
            "invalidateCodexAgentAppleBindingEvidence",
            "invalidateCodexAgentCAbiBootstrapEvidence",
        ).forEach { forbidden ->
            assertFalse(forbidden in contractSource, "Contract still owns downstream surface: $forbidden")
        }
        val coreCheck = contractSource.substringAfter("afterEvaluate {")
        assertTrue("tasks.named(\"check\").configure" in coreCheck)
        assertTrue("setDependsOn(listOf(" in coreCheck)
        assertTrue("verifyProtocolSource" in coreCheck)
        assertTrue("verifyKotlinBindingParity" in coreCheck)
        val verifySdk = sdkSource.substringAfter("tasks.register(\"verifySdk\")")
            .substringBefore("fun publicationTask")
        assertTrue("verifySdkBindingParity" in verifySdk)
        assertFalse("verifyJavaBindingParity" in verifySdk)
    }

    @Test
    fun `parity-only lifecycle selects no product owner task`() {
        withFixture { root, _ ->
            val result = runner(root, "verifySdkBindingParity", "--dry-run").build()
            val selected = Regex("^(:\\S+) SKIPPED$", RegexOption.MULTILINE)
                .findAll(result.output)
                .map { it.groupValues[1] }
                .toSet()
            assertEquals(
                setOf(
                    ":invalidateImportedSdkBindingParityOutput",
                    ":verifyImportedSdkBindingParity",
                    ":verifySdkBindingParity",
                ),
                selected,
                result.output,
            )
        }
    }

    private fun withFixture(block: (File, File) -> Unit) {
        val root = createTempDirectory("sdk-verification-task-graph").toFile()
        try {
            root.resolve("settings.gradle.kts").writeText("rootProject.name = \"sdk-verification-task-graph\"\n")
            root.resolve("build.gradle.kts").writeText(
                """
                plugins { id("codexagent.codex-runtime") }

                val evidenceProperty = "codexAgent.sdkBindingEvidenceDirectory"
                val apiProperty = "codexAgent.sdkCanonicalApiReport"
                val coverageProperty = "codexAgent.sdkCanonicalCoverageReceipt"
                val report = layout.buildDirectory.file("reports/sdk/imported-binding-parity.json")
                val preflight = tasks.register<Delete>("invalidateImportedSdkBindingParityOutput") {
                    delete(report)
                }
                val importedEvidence = layout.dir(providers.gradleProperty(evidenceProperty).map(::file))
                val importedApi = layout.file(providers.gradleProperty(apiProperty).map(::file))
                val importedCoverage = layout.file(providers.gradleProperty(coverageProperty).map(::file))
                val verifyImportedEvidence = tasks.register<VerifyImportedSdkBindingParityTask>(
                    "verifyImportedSdkBindingParity",
                ) {
                    dependsOn(preflight)
                    canonicalApiReport.set(importedApi)
                    canonicalCoverageReceipt.set(importedCoverage)
                    evidenceDirectory.set(importedEvidence)
                    resultFile.set(report)
                }
                val verifySdkBindingParity = tasks.register("verifySdkBindingParity") {
                    dependsOn(verifyImportedEvidence)
                }
                val verifySdkFacadePublicationMetadata = tasks.register("verifySdkFacadePublicationMetadata") {
                    dependsOn(verifySdkBindingParity)
                }
                val verifySdkFacadeConsumers = tasks.register("verifySdkFacadeConsumers") {
                    dependsOn(verifySdkBindingParity)
                }
                tasks.register("verifySdk") {
                    dependsOn(
                        verifySdkBindingParity,
                        verifySdkFacadePublicationMetadata,
                        verifySdkFacadeConsumers,
                    )
                }
                """.trimIndent() + "\n",
            )
            root.resolve("canonical-api.json").writeText("{}\n")
            root.resolve("canonical-coverage.json").writeText("{}\n")
            block(root, root.resolve("build/reports/sdk/imported-binding-parity.json"))
        } finally {
            root.deleteRecursively()
        }
    }

    private fun runner(root: File, vararg tasks: String) = GradleRunner.create()
        .withProjectDir(root)
        .withPluginClasspath()
        .withArguments(
            *tasks,
            "--gradle-user-home", cachedGradleUserHome,
            "--offline",
            "-PcodexAgent.sdkCanonicalApiReport=${root.resolve("canonical-api.json")}",
            "-PcodexAgent.sdkCanonicalCoverageReceipt=${root.resolve("canonical-coverage.json")}",
            "--configuration-cache",
            "--configuration-cache-problems=fail",
            "--console=plain",
            "--stacktrace",
        )
}
