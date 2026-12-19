import java.io.File
import java.lang.reflect.Proxy
import kotlin.io.path.createTempDirectory
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertTrue
import org.gradle.testkit.runner.BuildResult
import org.gradle.testkit.runner.TaskOutcome
import org.gradle.testkit.runner.UnexpectedBuildFailure

class ContractIsolationTimeoutTest {
    private val worker = "io.github.codex_agent_labs.codexagent.appserver.client.AppServerConnectionTest"
    private val method = "fullEventBufferFailsExplicitlyWithoutBlockingTheRuntimeReader"
    private val task = ":codex-agent-core:jvmTest"
    private val timeout = """
        <testsuite failures="1" errors="0"><testcase classname="$worker" name="$method()[jvm]">
        <failure type="java.util.concurrent.TimeoutException">java.util.concurrent.TimeoutException: $method() timed out after 2 minutes
        Caused by: org.junit.jupiter.api.AssertTimeoutPreemptively${'$'}ExecutionTimeoutException: Execution timed out in thread junit-timeout-thread-1
            at java.base@17.0.19/jdk.internal.misc.Unsafe.park(Native Method)
            at java.base@17.0.19/java.util.concurrent.locks.LockSupport.parkNanos(LockSupport.java:252)
            at app//kotlinx.coroutines.BlockingCoroutine.joinBlocking(Builders.kt:97)
            at app//kotlinx.coroutines.BuildersKt.runBlocking(Unknown Source)
            at app//$worker.$method(AppServerConnectionTest.kt:161)
        </failure></testcase></testsuite>
    """.trimIndent()

    private fun failBuild(fixture: File, xml: String, failed: List<String> = listOf(task), multiple: Boolean = false): Nothing {
        val reports = fixture.resolve("codex-agent-core/build/test-results/jvmTest")
        reports.mkdirs()
        if (xml.isNotEmpty()) reports.resolve("TEST-$worker.xml").writeText(xml)
        val result = Proxy.newProxyInstance(javaClass.classLoader, arrayOf(BuildResult::class.java)) { _, call, args ->
            when (call.name) {
                "taskPaths" -> {
                    check(args.single() == TaskOutcome.FAILED)
                    failed
                }
                "getOutput" -> if (multiple) "FAILURE: Build completed with 2 failures." else
                    "FAILURE: Build failed with an exception.\nExecution failed for task '$task'."
                else -> error(call.name)
            }
        } as BuildResult
        throw UnexpectedBuildFailure("nested verification failed", result)
    }

    @Test
    fun retryUsesCleanCopyAndIsReportedExactlyOnce() {
        val summary = File.createTempFile("summary", ".md")
        val output = File.createTempFile("output", ".txt")
        try {
            val attempts = mutableListOf<Boolean>()
            withContractIsolation(summary, output) { fixture, init, retry ->
                attempts.add(retry)
                assertTrue(init.readText().contains("junit.jupiter.execution.timeout.test.method.default"))
                assertTrue("separate_thread" in init.readText())
                assertTrue(fixture.list()!!.isEmpty())
                if (!retry) failBuild(fixture, timeout)
            }
            assertEquals(listOf(false, true), attempts)
            assertEquals(1, summary.readLines().count { "retry 1/1" in it })
            assertTrue("passed" in summary.readText())
            assertEquals(listOf("d56_retries=1"), output.readLines())
            output.writeText("")
            withContractIsolation(null, output) { _, _, retry -> assertTrue(!retry) }
            assertEquals(listOf("d56_retries=0"), output.readLines())
            output.writeText("")
            assertFailsWith<UnexpectedBuildFailure> {
                withContractIsolation(null, output) { fixture, _, _ -> failBuild(fixture, timeout) }
            }
            assertEquals(listOf("d56_retries=1"), output.readLines())
        } finally {
            output.delete()
            summary.delete()
        }
    }

    @Test
    fun secondParkFailsAndNoOtherFailureIsRetried() {
        fun expect(count: Int, report: String, tasks: List<String> = listOf(task), multiple: Boolean = false) {
            var calls = 0
            assertFailsWith<UnexpectedBuildFailure> {
                withContractIsolation(null) { fixture, _, _ ->
                    calls++
                    failBuild(fixture, report, tasks, multiple)
                }
            }
            assertEquals(count, calls)
        }
        expect(2, timeout)
        expect(1, timeout.replace("java.util.concurrent.TimeoutException", "java.lang.AssertionError"))
        expect(1, timeout.replace(":161", ":162"))
        expect(1, timeout.replace("joinBlocking", "other"))
        expect(1, timeout.replace(method, "unrelated"))
        expect(1, timeout.replace("</failure>", "Suppressed: java.lang.AssertionError</failure>"))
        expect(1, timeout.replace("</testcase>", "<failure type=\"AssertionError\"/></testcase>"))
        expect(1, timeout, listOf(task, ":another"))
        expect(1, timeout, multiple = true)
        expect(1, timeout.replace("parkNanos", "sleep"))
        expect(1, "")
        var calls = 0
        assertFailsWith<AssertionError> {
            withContractIsolation(null) { _, _, _ -> calls++; throw AssertionError() }
        }
        assertEquals(1, calls)
    }
}
