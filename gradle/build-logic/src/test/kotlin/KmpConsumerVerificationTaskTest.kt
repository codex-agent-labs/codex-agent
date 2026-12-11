import kotlin.io.path.createTempDirectory
import org.gradle.testkit.runner.GradleRunner
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertTrue
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject

class KmpConsumerVerificationTaskTest {
    @Test
    fun `Windows consumer uses explicit Java wrapper without a shell`() {
        val root = createTempDirectory("kmp-wrapper-command").toFile().canonicalFile
        try {
            val wrapper = root.resolve("gradlew.bat")
            val java = root.resolve("jdk with spaces/bin/java.exe")
            val arguments = listOf("-p", root.resolve("consumer & spaces").absolutePath, "compileKotlinMingwX64")
            assertEquals(listOf(java.absolutePath, "-Xmx64m", "-Xms64m",
                "-Dorg.gradle.appname=gradlew", "-jar",
                root.resolve("gradle/wrapper/gradle-wrapper.jar").absolutePath) + arguments,
                stagedConsumerCommand(wrapper, arguments, java))
            assertFailsWith<IllegalStateException> { stagedConsumerCommand(wrapper, arguments) }
            assertFailsWith<IllegalStateException> {
                stagedConsumerCommand(wrapper, arguments, root.resolve("cmd.exe"))
            }
            val posix = root.resolve("gradlew")
            assertEquals(listOf(posix.absolutePath) + arguments, stagedConsumerCommand(posix, arguments))
            assertFailsWith<IllegalStateException> { stagedConsumerCommand(posix, arguments, java) }
        } finally { root.deleteRecursively() }
    }

    @Test
    fun `promoted consumer report binds exact SDK Runtime target and tasks`() {
        val valid = promotedConsumerReport()
        assertEquals("android", verifyPromotedConsumerReport(valid, "consumer-android", "1.2.3", "2.3.4"))

        val invalid = buildList {
            add(JsonObject(valid - "runtimeVersion"))
            add(JsonObject(valid + ("extra" to JsonPrimitive(true))))
            add(JsonObject(valid + ("schemaVersion" to JsonPrimitive(5)) - "sdkVersion" - "runtimeVersion" +
                ("version" to JsonPrimitive("1.2.3"))))
            add(JsonObject(valid + ("sdkVersion" to JsonPrimitive("9.9.9"))))
            add(JsonObject(valid + ("runtimeVersion" to JsonPrimitive("9.9.9"))))
            add(JsonObject(valid + ("target" to JsonPrimitive("unknown"))))
            add(JsonObject(valid + ("tasks" to buildJsonArray { add(JsonPrimitive("wrong")) })))
            add(JsonObject(valid + ("tasks" to JsonArray(valid.getValue("tasks").let { it as JsonArray }.reversed()))))
            add(JsonObject(valid + ("tasks" to JsonArray(
                (valid.getValue("tasks") as JsonArray) + JsonPrimitive("compileAndroidMain"),
            ))))
        }
        invalid.forEach { report ->
            assertFailsWith<IllegalStateException> {
                verifyPromotedConsumerReport(report, "consumer-android", "1.2.3", "2.3.4")
            }
        }
    }

    @Test
    fun `consumer commands bind exact staged repository version and only their target`() {
        val tasks = stagedConsumerBuildTasks.getValue("node-js")
        val arguments = stagedConsumerArguments(
            java.io.File("/consumer"), java.io.File("/staging"), "0.2.0", "1.2.3", "node-js", tasks,
        )
        assertTrue("-PCENTRAL_STAGING=/staging" in arguments)
        assertTrue("-PcodexAgent.sdkVersion=0.2.0" in arguments)
        assertTrue("-PcodexAgent.runtimeVersion=1.2.3" in arguments)
        assertTrue("-PcodexAgent.consumerTarget=node-js" in arguments)
        assertEquals(listOf("compileKotlinJs"), tasks)
        assertFalse("compileKotlinWasmJs" in arguments)
        assertFalse("compileAndroidMain" in arguments)
        assertEquals(tasks, arguments.takeLast(tasks.size))
        assertTrue("--no-configuration-cache" in arguments)
        assertEquals(1, arguments.count { it == "--offline" })
        val verifiedArguments = stagedConsumerArguments(
            java.io.File("/consumer"), java.io.File("/staging"), "0.2.0", "1.2.3", "node-js", tasks,
            java.io.File("/outcomes.init.gradle.kts"),
        )
        assertTrue(listOf("--init-script", "/outcomes.init.gradle.kts") in verifiedArguments.windowed(2))
        assertEquals(stagedConsumerOutcomeTask, verifiedArguments.last())
        assertEquals(
            setOf("common", "android", "desktop", "ios-device", "ios-simulator", "node-js", "node-wasm"),
            stagedConsumerBuildTasks.keys,
        )
        assertEquals(listOf("compileKotlinJvm"), stagedConsumerBuildTasks.getValue("common"))
        assertEquals(
            listOf("compileAndroidMain", "compileAndroidMainJavaWithJavac"),
            stagedConsumerBuildTasks.getValue("android"),
        )
        assertTrue("compileJvmMainJava" in stagedConsumerBuildTasks.getValue("desktop"))
        assertTrue("runDesktopJavaConsumer" in stagedConsumerBuildTasks.getValue("desktop"))
    }

    @Test
    fun `outcome verifier rejects a silently skipped requested task`() {
        val root = createTempDirectory("kmp-consumer-outcome").toFile()
        try {
            root.resolve("settings.gradle.kts").writeText("rootProject.name = \"outcome-test\"\n")
            root.resolve("build.gradle.kts").writeText("""
                tasks.register("compiled") { doLast { println("compiled") } }
                tasks.register("unsupported") { onlyIf { false } }
            """.trimIndent())
            val initScript = root.resolve("outcomes.init.gradle.kts").apply {
                writeText(stagedConsumerOutcomeInitScript(listOf("compiled", "unsupported")))
            }
            val failure = assertFailsWith<org.gradle.testkit.runner.UnexpectedBuildFailure> {
                GradleRunner.create().withProjectDir(root).withArguments(
                    "compiled", "unsupported", stagedConsumerOutcomeTask,
                    "--init-script", initScript.absolutePath, "--offline", "--console=plain",
                ).build()
            }
            assertTrue("Staged consumer tasks did not execute" in failure.buildResult.output)
            assertTrue("unsupported" in failure.buildResult.output)
        } finally { root.deleteRecursively() }
    }

    @Test
    fun `outcome verifier accepts executed and up-to-date requested tasks`() {
        val root = createTempDirectory("kmp-consumer-outcome").toFile()
        try {
            root.resolve("settings.gradle.kts").writeText("rootProject.name = \"outcome-test\"\n")
            root.resolve("build.gradle.kts").writeText("""
                tasks.register("compiled") {
                    val proof = layout.buildDirectory.file("compiled.txt")
                    outputs.file(proof)
                    doLast { proof.get().asFile.writeText("compiled") }
                }
            """.trimIndent())
            val initScript = root.resolve("outcomes.init.gradle.kts").apply {
                writeText(stagedConsumerOutcomeInitScript(listOf("compiled")))
            }
            repeat(2) {
                GradleRunner.create().withProjectDir(root).withArguments(
                    "compiled", stagedConsumerOutcomeTask,
                    "--init-script", initScript.absolutePath, "--offline", "--console=plain",
                ).build()
            }
        } finally { root.deleteRecursively() }
    }

    @Test
    fun `consumer preparation is clean and writes only host SDK state`() {
        val root = createTempDirectory("kmp-consumer").toFile()
        try {
            val template = root.resolve("template").apply { mkdirs(); resolve("settings.gradle.kts").writeText("settings") }
            val consumer = root.resolve("consumer").apply { mkdirs(); resolve("stale").writeText("stale") }
            prepareStagedConsumer(template, consumer, "/sdk")
            assertFalse(consumer.resolve("stale").exists())
            assertEquals("settings", consumer.resolve("settings.gradle.kts").readText())
            assertEquals("sdk.dir=/sdk\n", consumer.resolve("local.properties").readText())
        } finally { root.deleteRecursively() }
    }

    private fun promotedConsumerReport() = buildJsonObject {
        put("schemaVersion", JsonPrimitive(6))
        put("result", JsonPrimitive("passed"))
        put("sdkVersion", JsonPrimitive("1.2.3"))
        put("runtimeVersion", JsonPrimitive("2.3.4"))
        put("repository", JsonPrimitive("CENTRAL_STAGING-only"))
        put("mavenGroup", JsonPrimitive(CodexAgentBuild.MAVEN_GROUP))
        put("target", JsonPrimitive("android"))
        put("tasks", buildJsonArray {
            stagedConsumerBuildTasks.getValue("android").forEach { add(JsonPrimitive(it)) }
        })
    }
}
