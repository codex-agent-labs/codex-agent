import java.io.File
import kotlin.io.path.createTempDirectory
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertTrue

class RuntimeSourceTestVerificationTest {
    private fun sources(vararg files: Pair<String, String>): File = createTempDirectory("runtime-source-tests").toFile().also { root ->
        files.forEach { (path, text) -> root.resolve(path).apply { parentFile.mkdirs() }.writeText(text) }
    }

    private val fixture = sources(
        "a/AlphaTest.kt" to """
            package io.example.runtime

            import kotlin.test.Test

            class AlphaTest {
                @Test
                fun plainName() = Unit

                @Test fun `spaced name`(): Unit = Unit

                fun helper() = Unit
            }

            private class Helper
        """.trimIndent(),
        "b/BetaTest.kt" to """
            package io.example.runtime.host

            class BetaTest {
                @kotlin.test.Test
                fun annotatedQualified() = Unit
            }

            class GammaTest {
                @Test
                fun second() {}
            }
        """.trimIndent(),
    )

    private val declared = setOf(
        "io.example.runtime.AlphaTest#plainName",
        "io.example.runtime.AlphaTest#spaced name",
        "io.example.runtime.host.BetaTest#annotatedQualified",
        "io.example.runtime.host.GammaTest#second",
    )

    private fun passed(ids: Iterable<String>) = ids.map { CanonicalTestResult(it, CanonicalTestStatus.PASSED) }

    @Test fun scannerFindsEveryDeclaredTestWithItsOwningClass() {
        assertEquals(declared, declaredKotlinTestIds(listOf(fixture.resolve("a"), fixture.resolve("b"))))
    }

    @Test fun scannerIgnoresMissingRootsAndRejectsADanglingAnnotation() {
        assertEquals(emptySet(), declaredKotlinTestIds(listOf(fixture.resolve("absent"))))
        val dangling = sources("X.kt" to "package p\nclass X {\n    @Test\n}\n")
        assertFailsWith<IllegalStateException> { declaredKotlinTestIds(listOf(dangling)) }
    }

    @Test fun theExactPassingSuiteIsAccepted() {
        assertEquals(4, requireExactPassingSuite("suite", declared, passed(declared)))
    }

    @Test fun missingUnexpectedSkippedOrFailedTestsAreRejected() {
        val cases = listOf(
            passed(declared.drop(1)),
            passed(declared + "io.example.runtime.AlphaTest#unreviewed"),
            passed(declared.drop(1)) + CanonicalTestResult(declared.first(), CanonicalTestStatus.SKIPPED),
            passed(declared.drop(1)) + CanonicalTestResult(declared.first(), CanonicalTestStatus.FAILED),
        )
        for (results in cases) {
            assertFailsWith<IllegalStateException> { requireExactPassingSuite("suite", declared, results) }
        }
        assertFailsWith<IllegalStateException> { requireExactPassingSuite("suite", emptySet(), emptyList()) }
    }

    @Test fun kotlinMultiplatformTargetIdentitiesAreRequiredExactly() {
        val js = declared.map { "jsNodeTest.$it[js, node]" }
        assertEquals(4, requireExactPassingSuite("suite", declared, passed(js), "jsNodeTest.", "[js, node]"))
        val jvm = declared.map { "$it[jvm]" }
        assertEquals(4, requireExactPassingSuite("suite", declared, passed(jvm), nameSuffix = "[jvm]"))
        for (wrong in listOf(passed(declared), passed(jvm), passed(declared.map { "jsNodeTest.$it" }))) {
            assertFailsWith<IllegalStateException> {
                requireExactPassingSuite("suite", declared, wrong, "jsNodeTest.", "[js, node]")
            }
        }
        assertFailsWith<IllegalStateException> { requireExactPassingSuite("suite", declared, passed(declared), nameSuffix = "[jvm]") }
    }

    @Test fun excludedTestsMustBeDeclaredAndEverythingElseMustRun() {
        val lifecycle = declared.filter { "GammaTest" in it }.toSet()
        val native = (declared - lifecycle).map { "testImportedX.$it[x]" }
        assertEquals(3, requireExactPassingSuite("suite", declared, passed(native), "testImportedX.", "[x]", lifecycle))
        assertFailsWith<IllegalStateException> {
            requireExactPassingSuite("suite", declared, passed(native), "testImportedX.", "[x]", lifecycle + "p.Absent#m")
        }
        assertFailsWith<IllegalStateException> {
            requireExactPassingSuite("suite", declared, passed(native.drop(1)), "testImportedX.", "[x]", lifecycle)
        }
        assertFailsWith<IllegalStateException> {
            requireExactPassingSuite("suite", declared, passed(native), "testImportedX.", "[x]", emptySet())
        }
    }

    @Test fun theReportIsDeterministicAndSorted() {
        val report = runtimeSourceTestReport("runtime-jvm-source-tests", declared.reversed().toSet())
        assertEquals(report, runtimeSourceTestReport("runtime-jvm-source-tests", declared))
        assertTrue(report.startsWith("{\"schemaVersion\":1,\"suite\":\"runtime-jvm-source-tests\",\"tests\":4,"))
        assertTrue(report.endsWith("\"io.example.runtime.host.GammaTest#second\"]}\n"))
    }

    private fun runtimeDesktopTests(vararg sourceSets: String): Set<String> {
        val module = File("../../codex-agent-runtime-desktop/src").canonicalFile
        return declaredKotlinTestIds(sourceSets.map { module.resolve("$it/kotlin") })
    }

    @Test fun theRuntimeDesktopModuleDeclaresTheReviewedSuiteSizes() {
        mapOf(
            33 to runtimeDesktopTests("commonTest", "desktopTest", "jvmTest"),
            34 to runtimeDesktopTests("commonTest", "webTest", "jsTest"),
            21 to runtimeDesktopTests("commonTest", "webTest", "wasmJsTest"),
            244 to runtimeDesktopTests("commonTest", "desktopTest", "nativeTest"),
        ).forEach { (size, ids) -> assertEquals(size, ids.size, ids.joinToString("\n")) }
        val native = runtimeDesktopTests("commonTest", "desktopTest", "nativeTest")
        val lifecycle = native.filter { it.startsWith("$DESKTOP_RUNTIME_TEST_CLASS#") }.toSet()
        assertEquals(desktopRuntimeTestMethods.map { "$DESKTOP_RUNTIME_TEST_CLASS#$it" }.toSet(), lifecycle)
    }
}
