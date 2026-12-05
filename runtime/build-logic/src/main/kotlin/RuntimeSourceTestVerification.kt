import java.io.File
import org.gradle.api.DefaultTask
import org.gradle.api.file.ConfigurableFileCollection
import org.gradle.api.file.DirectoryProperty
import org.gradle.api.file.RegularFileProperty
import org.gradle.api.provider.Property
import org.gradle.api.provider.SetProperty
import org.gradle.api.tasks.Input
import org.gradle.api.tasks.InputDirectory
import org.gradle.api.tasks.InputFiles
import org.gradle.api.tasks.OutputFile
import org.gradle.api.tasks.PathSensitive
import org.gradle.api.tasks.PathSensitivity
import org.gradle.api.tasks.TaskAction
import org.gradle.work.DisableCachingByDefault

/*
 * Phase 9.5.1: the full Runtime source suites move from the retired legacy lanes into the phase
 * pipeline. A phase may consume its suite only if every @Test declared in the given source roots
 * ran and passed: no missing, unexpected, skipped or failed test. The report is deterministic
 * (sorted IDs, no timestamps) and lives outside the reusable product outputs.
 */

private val PACKAGE = Regex("""^\s*package\s+([A-Za-z_][\w.]*)""")
private val CLASS = Regex("""^\s*(?:(?:public|internal|private|open|abstract|data|sealed|inner)\s+)*class\s+([A-Za-z_]\w*)""")
private val TEST_ANNOTATION = Regex("""^\s*@(?:kotlin\.test\.)?Test\b(?!\w)""")
private val FUNCTION = Regex("""\bfun\s+(`[^`]+`|[A-Za-z_]\w*)\s*\(""")

/** Every `<package>.<Class>#<method>` declared with @Test under the given Kotlin source roots. */
internal fun declaredKotlinTestIds(sourceRoots: Iterable<File>): Set<String> {
    val ids = sortedSetOf<String>()
    for (root in sourceRoots) {
        if (!root.exists()) continue
        root.walkTopDown().filter { it.isFile && it.extension == "kt" }.sortedBy { it.path }.forEach { file ->
            var packageName = ""
            var className: String? = null
            var pending = false
            file.readLines().forEachIndexed { index, line ->
                PACKAGE.find(line)?.let { packageName = it.groupValues[1] }
                CLASS.find(line)?.let { className = it.groupValues[1] }
                if (TEST_ANNOTATION.containsMatchIn(line)) pending = true
                if (pending) {
                    FUNCTION.find(line)?.let { match ->
                        val owner = checkNotNull(className) { "@Test outside a class at ${file.path}:${index + 1}" }
                        val method = match.groupValues[1].removeSurrounding("`")
                        val qualified = if (packageName.isEmpty()) owner else "$packageName.$owner"
                        check(ids.add("$qualified#$method")) { "Duplicate test identity $qualified#$method" }
                        pending = false
                    }
                }
            }
            check(!pending) { "@Test without a function in ${file.path}" }
        }
    }
    return ids
}

/**
 * The ID a declared `<package>.<Class>#<method>` has in the test task's JUnit XML. Kotlin Multiplatform
 * appends the target to every method name (`[jvm]`, `[js, node]`, `[wasmJs, node]`, `[macosArm64]`) and
 * prefixes the class with the test task name on JS, Wasm and native (`jsNodeTest.`); JVM has no prefix.
 */
internal fun executedTestId(declared: String, classPrefix: String, nameSuffix: String): String = "$classPrefix$declared$nameSuffix"

/** Requires the executed results to be exactly the declared tests, all passed. Returns the count. */
internal fun requireExactPassingSuite(
    suite: String,
    declaredTests: Set<String>,
    results: List<CanonicalTestResult>,
    classPrefix: String = "",
    nameSuffix: String = "",
    excludedTests: Set<String> = emptySet(),
): Int {
    check(declaredTests.isNotEmpty()) { "$suite declares no tests" }
    // Excluded tests run exactly elsewhere; each must be declared, and the rest must run here.
    check(declaredTests.containsAll(excludedTests)) { "$suite excludes undeclared tests: ${excludedTests - declaredTests}" }
    val declared = (declaredTests - excludedTests).map { executedTestId(it, classPrefix, nameSuffix) }.toSortedSet()
    val executed = results.map { it.testId }.toSortedSet()
    val missing = declared - executed
    val unexpected = executed - declared
    val notPassed = results.filter { it.status != CanonicalTestStatus.PASSED }.map { "${it.testId}=${it.status}" }.sorted()
    check(missing.isEmpty() && unexpected.isEmpty() && notPassed.isEmpty()) {
        "$suite is not the exact passing declared suite: missing=$missing unexpected=$unexpected notPassed=$notPassed"
    }
    return executed.size
}

internal fun runtimeSourceTestReport(suite: String, ids: Set<String>): String = buildString {
    append("{\"schemaVersion\":1,\"suite\":\"").append(suite).append("\",\"tests\":").append(ids.size).append(",\"testIds\":[")
    ids.sorted().forEachIndexed { index, id ->
        if (index > 0) append(',')
        append('"').append(id.replace("\\", "\\\\").replace("\"", "\\\"")).append('"')
    }
    append("]}\n")
}

@DisableCachingByDefault(because = "Verifies the results of the test task that ran in this build")
abstract class VerifyRuntimeSourceTestsTask : DefaultTask() {
    init {
        executedClassPrefix.convention("")
        excludedTests.convention(emptySet())
    }

    @get:Input abstract val suite: Property<String>
    @get:InputFiles @get:PathSensitive(PathSensitivity.RELATIVE)
    abstract val sourceRoots: ConfigurableFileCollection
    @get:Input abstract val excludedTests: SetProperty<String>
    @get:Input abstract val executedClassPrefix: Property<String>
    @get:Input abstract val executedNameSuffix: Property<String>
    @get:InputDirectory @get:PathSensitive(PathSensitivity.RELATIVE)
    abstract val results: DirectoryProperty
    @get:OutputFile abstract val report: RegularFileProperty

    @TaskAction fun verify() {
        val declared = declaredKotlinTestIds(sourceRoots.files)
        val count = requireExactPassingSuite(
            suite.get(), declared, readCanonicalTestResults(results.get().asFile),
            executedClassPrefix.get(), executedNameSuffix.get(), excludedTests.get(),
        )
        report.get().asFile.apply { parentFile.mkdirs() }.writeText(runtimeSourceTestReport(suite.get(), declared - excludedTests.get()))
        logger.lifecycle("${suite.get()}: $count declared tests ran and passed")
    }
}
