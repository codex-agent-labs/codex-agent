import java.io.File
import java.util.zip.ZipFile
import javax.xml.parsers.DocumentBuilderFactory
import kotlin.io.path.createTempDirectory
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.int
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.gradle.testkit.runner.GradleRunner
import org.gradle.testkit.runner.TaskOutcome
import org.gradle.testkit.runner.UnexpectedBuildFailure
import org.w3c.dom.Element

class ContractIsolationFixtureTest {
    private val gradleUserHome = System.getenv("GRADLE_USER_HOME")
        ?: File(System.getProperty("user.home"), ".gradle").absolutePath
    private val repository = generateSequence(File(System.getProperty("user.dir")).canonicalFile) { it.parentFile }
        .first { it.resolve("settings.gradle.kts").isFile && it.resolve("codex-agent-core").isDirectory }

    private val contractBuildLogicSourceFiles = listOf(
        "CanonicalTestResultsClient.kt",
        "CentralBundleTasks.kt",
        "CodexAgentBuild.kt",
        "CrossLanguageApiCoverage.kt",
        "CrossLanguageApiDiscovery.kt",
        "CrossLanguageApiDiscoveryCli.kt",
        "CrossLanguageApiEvidence.kt",
        "CrossLanguageApiReportCodec.kt",
        "CrossLanguageApiTasks.kt",
        "CrossLanguageBindingAudit.kt",
        "CrossLanguageBindingParity.kt",
        "CrossLanguageBindingReceipt.kt",
        "CrossLanguageBindingTasks.kt",
        "CrossLanguageCAbiClient.kt",
        "CrossLanguageKotlinBindingEvidence.kt",
        "MavenRepositoryTasks.kt",
        "PackagedProductPython.kt",
        "ProductOutputManifestGradleTask.kt",
        "ProductPythonTooling.kt",
        "ProductVersionIdentity.kt",
        "ProductVersions.kt",
        "ReleaseIo.kt",
        "VerifyProtocolSourceTask.kt",
        "codexagent.contract-product.gradle.kts",
        "codexagent.core-verification.gradle.kts",
    )
    @Test
    fun `explicit Contract build logic closure compiles alone`() {
        val fixture = createTempDirectory("contract-build-logic").toFile()
        try {
            copyContractBuildLogic(fixture)
            val result = GradleRunner.create()
                .withProjectDir(fixture.resolve("gradle/build-logic"))
                .withArguments(
                    "compileKotlin",
                    "--gradle-user-home", gradleUserHome,
                    "-Pkotlin.daemon.jvmargs=-Xmx2g",
                    "--offline",
                    "--configuration-cache",
                    "--configuration-cache-problems=fail",
                    "--stacktrace",
                )
                .build()
            assertTrue(
                result.task(":compileKotlin")?.outcome in setOf(
                    TaskOutcome.SUCCESS,
                    TaskOutcome.FROM_CACHE,
                    TaskOutcome.UP_TO_DATE,
                ),
            )
        } finally {
            fixture.deleteRecursively()
        }
    }

    @Test
    fun `copied Contract publishes and proves canonical behavior without downstream sources`() {
        withContractIsolation(
            System.getenv("GITHUB_STEP_SUMMARY")?.let(::File),
            System.getenv("GITHUB_OUTPUT")?.let(::File),
        ) { fixture, init, retry ->
            copyDirectory("gradle/release/contract-isolation-fixture", fixture)
            copyFile("gradle/release/versions/contract.txt", fixture)
            val contractVersion = fixture.resolve("gradle/release/versions/contract.txt").readText().trim()
            copyContractBuildLogic(fixture)
            copyFile("codex-agent-core/build.gradle.kts", fixture)
            copyFile("codex-agent-core/gradle.lockfile", fixture)
            copyDirectory("codex-agent-core/src", fixture)
            copyDirectory("codex-agent-core/protocol", fixture)
            copyFile(".gitattributes", fixture)
            copyFile(".github/workflows/product-validation.yml", fixture)
            copyFile("gradlew", fixture)
            copyFile("gradlew.bat", fixture)
            copyFile("settings-gradle.lockfile", fixture)
            copyFile("gradle/verification-metadata.xml", fixture)
            copyDirectory("gradle/wrapper", fixture)
            copyFile("ci/impact.py", fixture)
            listOf("__init__.py", "__main__.py", "contract.py", "contract_model.py",
                "inventory.py", "zip_central_directory.py", "receipt.py", "test_results.py").forEach {
                copyFile("ci/products/$it", fixture)
            }
            assertFalse(fixture.resolve("ci/products/registry.py").exists())
            copyFile("ci/lanes/contract-product.production.pathspec", fixture)
            copyFile("ci/lanes/contract-product.test.pathspec", fixture)
            assertFalse(fixture.resolve("ci/products/aggregate.py").exists())

            listOf(
                "codex-agent-sdk",
                "codex-agent-runtime-android",
                "codex-agent-runtime-desktop",
                "codex-agent-runtime-ios",
                "codex-agent-bindings",
                "tooling",
            ).forEach { assertFalse(fixture.resolve(it).exists(), it) }
            assertFalse(
                "codexAgent.runtimeVersion" in fixture.resolve("build.gradle.kts").readText(),
                "Contract isolation must not define a Runtime version",
            )
            val copiedBuildLogicSources = fixture.resolve("gradle/build-logic/src/main/kotlin")
                .walkTopDown()
                .filter(File::isFile)
                .map { it.relativeTo(fixture.resolve("gradle/build-logic/src/main/kotlin")).invariantSeparatorsPath }
                .toSet()
            assertEquals(
                contractBuildLogicSourceFiles.toSet(),
                copiedBuildLogicSources,
                "Contract fixture build logic must be the exact dependency-closed allow-list",
            )
            runGit(fixture, "init")
            runGit(fixture, "config", "user.name", "Contract Isolation Fixture")
            runGit(fixture, "config", "user.email", "contract-isolation@example.invalid")
            runGit(fixture, "config", "commit.gpgsign", "false")
            runGit(fixture, "add", ".")
            runGit(fixture, "commit", "-m", "fixture")
            assertTrue(runGit(fixture, "status", "--porcelain").isBlank())

            provisionContractDependencies(fixture)

            val legacyPrivateKey =
                fixture.resolve("build/contract-product/development-key/development-ed25519")
            legacyPrivateKey.parentFile.mkdirs()
            legacyPrivateKey.writeText("must be deleted\n")
            val staleMavenFile =
                fixture.resolve("build/contract-product/maven-repository/stale-before-reset.txt")
            staleMavenFile.parentFile.mkdirs()
            staleMavenFile.writeText("must be deleted by accepted preparation\n")

            val result = GradleRunner.create()
                .withProjectDir(fixture)
                .withArguments(
                    "verifyContract", "--init-script", init.absolutePath,
                    "--gradle-user-home", gradleUserHome,
                    "-Pkotlin.daemon.jvmargs=-Xmx2g",
                    "--offline",
                    "--configuration-cache",
                    "--configuration-cache-problems=fail",
                    "--stacktrace",
                )
                .build()

            if (retry) assertEquals(TaskOutcome.SUCCESS, result.task(CORE_TEST)?.outcome, CORE_TEST)
            val contractPublications = listOf(
                "KotlinMultiplatform",
                "Android",
                "Jvm",
                "IosArm64",
                "IosSimulatorArm64",
                "MacosArm64",
                "MacosX64",
                "LinuxArm64",
                "LinuxX64",
                "MingwX64",
                "Js",
                "WasmJs",
            ).map { publication ->
                ":codex-agent-core:publish${publication}PublicationToCONTRACT_BUNDLE_STAGINGRepository"
            }
            val lifecycleAndEvidence = listOf(
                ":prepareContractInputs",
                ":stageContractBundleInputs",
                ":deleteLegacyContractDevelopmentKey",
                ":assembleContractBundle",
                ":verifyContractBundle",
                ":verifyContract",
                ":codex-agent-core:discoverCrossLanguageApi",
                ":codex-agent-core:verifyProtocolSource",
                ":codex-agent-core:verifyCrossLanguageApiCoverage",
                ":codex-agent-core:verifyKotlinBindingParity",
            )
            (contractPublications + lifecycleAndEvidence).forEach { task ->
                assertTrue(result.task(task)?.outcome in setOf(TaskOutcome.SUCCESS, TaskOutcome.FROM_CACHE), task)
            }
            assertEquals(TaskOutcome.SUCCESS, result.task(":resetContractMavenRepository")?.outcome)
            assertFalse(staleMavenFile.exists())
            val stagedGroup = fixture.resolve(
                "build/contract-product/maven-repository/io/github/codex-agent-labs",
            )
            facadePublicationSpecs.map { it.coreArtifact }.forEach { artifact ->
                val versionDirectory = stagedGroup.resolve("$artifact/$contractVersion")
                assertTrue(versionDirectory.isDirectory, versionDirectory.path)
                assertTrue(
                    versionDirectory.listFiles().orEmpty().any { it.isFile && it.extension == "pom" },
                    "Missing POM for $artifact",
                )
            }

            val report = fixture.resolve("codex-agent-core/build/reports/cross-language-api/canonical-api.json")
            val coverage = fixture.resolve("codex-agent-core/build/reports/cross-language-api/canonical-coverage.json")
            assertEquals(556, readCrossLanguageCanonicalApiEvidence(report, coverage).memberKeys.size)
            assertEquals(
                CrossLanguageBinding.KOTLIN,
                readCrossLanguageBindingReceipt(
                    fixture.resolve("codex-agent-core/build/reports/cross-language-api/bindings/kotlin-parity.json"),
                ).language,
            )

            val bundle = fixture.resolve("build/contract-product/bundle/codex-agent-contract-$contractVersion.zip")
            assertTrue(bundle.isFile)
            assertFalse(fixture.resolve("build/contract-product/bundle/development-ed25519.pub").exists())
            assertFalse(fixture.walkTopDown().any { it.name == "development-ed25519" })
            ZipFile(bundle).use { archive ->
                val entry = assertNotNull(archive.getEntry("contract-manifest.json"))
                val manifest = archive.getInputStream(entry).bufferedReader().use { reader ->
                    Json.parseToJsonElement(reader.readText()).jsonObject
                }
                assertEquals(556, manifest.getValue("capabilityCount").jsonPrimitive.int)
                assertFalse("producer" in manifest)
                assertFalse("signing" in manifest)
                assertNull(archive.getEntry("contract-manifest.sig"))
            }

            val dirtyInput = fixture.resolve("codex-agent-core/src/commonMain/kotlin")
                .walkTopDown()
                .first { it.isFile && it.extension == "kt" }
            val dirtyRelativePath = dirtyInput.relativeTo(fixture).invariantSeparatorsPath
            val cleanInput = dirtyInput.readBytes()
            legacyPrivateKey.parentFile.mkdirs()
            legacyPrivateKey.writeText("must survive failed preparation\n")
            staleMavenFile.parentFile.mkdirs()
            staleMavenFile.writeText("must survive failed preparation\n")
            dirtyInput.appendText("\n// dirty Contract input for fail-closed fixture\n")
            val successfulOutcomes = setOf(
                TaskOutcome.SUCCESS,
                TaskOutcome.FROM_CACHE,
                TaskOutcome.UP_TO_DATE,
                TaskOutcome.NO_SOURCE,
            )
            val lifecycleTasks = setOf(
                ":stageContractBundleInputs",
                ":deleteLegacyContractDevelopmentKey",
                ":assembleContractBundle",
                ":verifyContractBundle",
                ":verifyContract",
            )
            try {
                listOf(
                    "verifyContract",
                    "verifyContract",
                    "vCB",
                    ":codex-agent-core:compileKotlinJvm",
                    ":codex-agent-c:vKBP",
                    ":codex-agent-c:publishJvmPublicationToCONTRACT_BUNDLE_STAGINGRepository",
                    "deleteLegacyContractDevelopmentKey",
                ).forEachIndexed { index, selector ->
                    val arguments = mutableListOf(
                        selector, "--init-script", init.absolutePath,
                        "--gradle-user-home", gradleUserHome,
                        "-Pkotlin.daemon.jvmargs=-Xmx2g",
                        "--offline",
                        "--continue",
                        "--configuration-cache",
                        "--configuration-cache-problems=fail",
                        "--stacktrace",
                    )
                    if (selector == ":codex-agent-core:compileKotlinJvm") arguments += "--parallel"
                    val rejected = GradleRunner.create()
                        .withProjectDir(fixture)
                        .withArguments(arguments)
                        .buildAndFail()
                    assertTrue(
                        "Contract input worktree does not match the requested revision" in rejected.output,
                        selector,
                    )
                    assertTrue(dirtyRelativePath in rejected.output, selector)
                    assertTrue(
                        rejected.task(":prepareContractInputs")?.outcome == TaskOutcome.FAILED,
                        selector,
                    )
                    assertTrue(
                        rejected.task(":resetContractMavenRepository")?.outcome !in successfulOutcomes,
                        selector,
                    )
                    if (index < 2) assertTrue("Reusing configuration cache." in rejected.output, selector)
                    assertTrue(
                        rejected.tasks.none { task ->
                            task.outcome in successfulOutcomes && (
                                task.path.startsWith(":codex-agent-core:") ||
                                    task.path in lifecycleTasks
                                )
                        },
                        "Contract/Core task executed after failed preparation for $selector",
                    )
                    assertTrue(legacyPrivateKey.readText() == "must survive failed preparation\n", selector)
                    assertTrue(staleMavenFile.readText() == "must survive failed preparation\n", selector)
                }
            } finally {
                dirtyInput.writeBytes(cleanInput)
            }
            assertTrue(runGit(fixture, "diff", "--exit-code", "HEAD", "--", dirtyRelativePath).isBlank())

            val cleanup = GradleRunner.create()
                .withProjectDir(fixture)
                .withArguments(
                    "deleteLegacyContractDevelopmentKey",
                    "--gradle-user-home", gradleUserHome,
                    "-Pkotlin.daemon.jvmargs=-Xmx2g",
                    "--offline",
                    "--configuration-cache",
                    "--configuration-cache-problems=fail",
                    "--stacktrace",
                )
                .build()
            assertTrue(
                cleanup.task(":deleteLegacyContractDevelopmentKey")?.outcome == TaskOutcome.SUCCESS,
            )
            assertFalse(legacyPrivateKey.exists())

            val forbiddenTaskPrefixes = listOf(
                ":codex-agent-sdk:",
                ":codex-agent-runtime-",
                ":codex-agent-bindings:",
                ":tooling:",
            )
            val forbiddenTasks = result.tasks.map { it.path }.filter { path ->
                forbiddenTaskPrefixes.any(path::startsWith)
            }
            assertTrue(forbiddenTasks.isEmpty(), "Executed downstream tasks: $forbiddenTasks")
            val forbiddenContractTasks = setOf(
                ":codex-agent-core:verifyJavaBindingParity",
                ":codex-agent-core:invalidateJavaScriptTypeScriptBindingParityOutput",
                ":codex-agent-core:invalidateCodexAgentAppleBindingEvidence",
                ":codex-agent-core:invalidateCodexAgentCAbiBootstrapEvidence",
            )
            assertTrue(
                result.tasks.none { it.path in forbiddenContractTasks },
                "Executed non-Contract parity tasks: ${result.tasks.map { it.path }.filter { it in forbiddenContractTasks }}",
            )
        }
    }

    private fun copyFile(path: String, fixture: File) {
        val source = repository.resolve(path)
        val target = fixture.resolve(path)
        target.parentFile.mkdirs()
        source.copyTo(target)
    }

    private fun provisionContractDependencies(fixture: File) {
        val preparation = createTempDirectory("contract-fixture-dependencies").toFile()
        try {
            val init = preparation.resolve("dependencies.init.gradle")
            init.writeText(
                """
                gradle.projectsEvaluated {
                    if (gradle.rootProject.name != 'codex-agent-contract-isolation') return
                    def core = gradle.rootProject.project(':codex-agent-core')
                    gradle.rootProject.tasks.register('provisionContractFixtureDependencies') {
                        doLast {
                            core.configurations.findAll { configuration ->
                                // Commonized cinterop views require generated outputs, not downloadable modules.
                                configuration.canBeResolved && configuration.attributes.getAttribute(
                                    org.gradle.api.attributes.Usage.USAGE_ATTRIBUTE)?.name != 'kotlin-commonized-cinterop'
                            }.sort { it.name }.each { configuration -> configuration.resolve() }
                        }
                    }
                }
                """.trimIndent(),
            )
            // Populate only declared dependency files; the acceptance build below remains offline.
            val result = GradleRunner.create().withProjectDir(fixture).withArguments(
                "provisionContractFixtureDependencies", "--init-script", init.absolutePath,
                "--gradle-user-home", gradleUserHome, "--offline", "-Pkotlin.daemon.jvmargs=-Xmx2g",
                "--no-configuration-cache", "--stacktrace",
            ).build()
            assertEquals(TaskOutcome.SUCCESS, result.task(":provisionContractFixtureDependencies")?.outcome)
            assertFalse(result.tasks.any { it.path.startsWith(":codex-agent-core:") },
                "Dependency preparation must not execute Contract product tasks: ${result.tasks.map { it.path }}")
            assertTrue(runGit(fixture, "status", "--porcelain", "--untracked-files=no").isBlank())
        } finally {
            preparation.deleteRecursively()
        }
    }

    private fun copyContractBuildLogic(fixture: File) {
        copyFile("gradle/libs.versions.toml", fixture)
        copyFile("gradle/build-logic/build.gradle.kts", fixture)
        copyFile("gradle/build-logic/settings.gradle.kts", fixture)
        contractBuildLogicSourceFiles.forEach { fileName ->
            copyFile("gradle/build-logic/src/main/kotlin/$fileName", fixture)
        }
    }

    private fun copyDirectory(path: String, fixture: File) {
        val source = repository.resolve(path)
        val target = if (path == "gradle/release/contract-isolation-fixture") fixture else fixture.resolve(path)
        check(source.copyRecursively(target)) { "Could not copy $path" }
    }

    private fun runGit(repository: File, vararg arguments: String): String {
        val process = ProcessBuilder(listOf("git", *arguments))
            .directory(repository)
            .redirectErrorStream(true)
            .start()
        val output = process.inputStream.bufferedReader().use { it.readText() }
        check(process.waitFor() == 0) { "git ${arguments.joinToString(" ")} failed:\n$output" }
        return output.trim()
    }
}

// D56. Only the copied Contract's JVM task gets a deadline. Use the same init script for
// the dirty-input probes so they must still reuse the positive build's configuration cache.
private const val CORE_TEST = ":codex-agent-core:jvmTest"
private const val BUFFER_TEST = "fullEventBufferFailsExplicitlyWithoutBlockingTheRuntimeReader"
private const val CONNECTION = "io.github.codex_agent_labs.codexagent.appserver.client.AppServerConnectionTest"

private fun onlyBufferStall(fixture: File): Boolean {
    val reports = fixture.resolve("codex-agent-core/build/test-results/jvmTest")
    val xml = DocumentBuilderFactory.newInstance().apply {
        setFeature("http://apache.org/xml/features/disallow-doctype-decl", true)
    }.newDocumentBuilder()
    var found = false
    for (file in reports.listFiles() ?: return false) {
        if (!file.name.startsWith("TEST-") || file.extension != "xml") continue
        val suite = xml.parse(file).documentElement
        val failures = suite.getElementsByTagName("failure")
        if (suite.tagName != "testsuite" || suite.getAttribute("errors") != "0" ||
            suite.getElementsByTagName("error").length != 0 ||
            suite.getAttribute("failures") != failures.length.toString()
        ) return false
        if (failures.length == 0) continue
        if (found || failures.length != 1) return false
        val failure = failures.item(0) as Element
        val case = failure.parentNode as Element
        val stack = failure.textContent.lines().map(String::trim)
        val cause = stack.singleOrNull { it.startsWith("Caused by:") } ?: return false
        // JDK stack frames can include the module version or a class-loader name (e.g. app//).
        val frames = stack.filter { it.startsWith("at ") }.map { it.removePrefix("at ").substringAfterLast('/') }
        if (case.tagName != "testcase" || case.getAttribute("classname") != CONNECTION ||
            case.getAttribute("name") != "$BUFFER_TEST()[jvm]" ||
            failure.getAttribute("type") != "java.util.concurrent.TimeoutException" ||
            stack.first() != "java.util.concurrent.TimeoutException: $BUFFER_TEST() timed out after 2 minutes" ||
            !cause.startsWith("Caused by: org.junit.jupiter.api.AssertTimeoutPreemptively\$ExecutionTimeoutException: ") ||
            stack.any { "Assertion" in it || it.startsWith("Suppressed:") } ||
            frames.none { it.startsWith("jdk.internal.misc.Unsafe.park(") } ||
            frames.none { it.startsWith("java.util.concurrent.locks.LockSupport.parkNanos(") } ||
            frames.none { it.startsWith("kotlinx.coroutines.BlockingCoroutine.joinBlocking(") } ||
            frames.none { it.startsWith("kotlinx.coroutines.BuildersKt.runBlocking(") } ||
            "$CONNECTION.$BUFFER_TEST(AppServerConnectionTest.kt:161)" !in frames
        ) return false
        found = true
    }
    return found
}

internal fun withContractIsolation(summary: File?, output: File? = null, run: (File, File, Boolean) -> Unit) {
    fun report(message: String) {
        System.err.println("D56 $message")
        summary?.appendText("**D56** $message\n\n")
    }
    for (retry in listOf(false, true)) {
        val temp = createTempDirectory("contract-isolation").toFile()
        try {
            val fixture = temp.resolve("checkout").apply { check(mkdir()) }
            val init = temp.resolve("timeout.init.gradle")
            init.writeText(
                """
                gradle.projectsEvaluated {
                    if (gradle.parent == null && gradle.rootProject.name == 'codex-agent-contract-isolation') {
                        gradle.rootProject.project(':codex-agent-core').tasks.named('jvmTest') {
                            // Capture the parked stack before cancellation can trip assertFailsWith in the coroutine.
                            systemProperty 'junit.jupiter.execution.timeout.thread.mode.default', 'separate_thread'
                            systemProperty 'junit.jupiter.execution.timeout.test.method.default', '2 m'
                        }
                    }
                }
                """.trimIndent(),
            )
            try {
                run(fixture, init, retry)
                if (retry) {
                    report("Contract isolation passed on the second attempt.")
                } else {
                    output?.appendText("d56_retries=0\n")
                    summary?.appendText("**D56** Contract isolation retries 0/1.\n\n")
                }
                return
            } catch (failure: UnexpectedBuildFailure) {
                val build = failure.buildResult
                if (retry || build.taskPaths(TaskOutcome.FAILED) != listOf(CORE_TEST) ||
                    build.output.lineSequence().filter { it.startsWith("FAILURE:") }.singleOrNull() !=
                        "FAILURE: Build failed with an exception." ||
                    "Execution failed for task '$CORE_TEST'." !in build.output ||
                    !onlyBufferStall(fixture)
                ) throw failure
                // Record before retrying so a second park cannot hide the first.
                output?.appendText("d56_retries=1\n")
                report("$CORE_TEST $BUFFER_TEST parked at line 161 for two minutes. Fresh fixture, retry 1/1.")
            }
        } finally {
            temp.deleteRecursively()
        }
    }
}
