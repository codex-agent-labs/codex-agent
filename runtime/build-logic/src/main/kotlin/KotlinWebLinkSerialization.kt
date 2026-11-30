import org.gradle.api.Project
import org.gradle.api.services.BuildService
import org.gradle.api.services.BuildServiceParameters
import org.jetbrains.kotlin.gradle.targets.js.ir.KotlinJsIrLink

/*
 * 9.5.1 (S39/S40): once jsNodeTest gated node-js/binary, the JS test link ran beside the production link in
 * the shared Kotlin daemon, and production DCE spun forever in a corrupted HashMap (thread dump: 38 min of CPU
 * in UsefulDeclarationProcessor.isReachable -> HashMap$TreeNode.find). Kotlin/JS and Wasm IR links share
 * compiler state in the daemon, so they run one at a time; every other task stays parallel.
 */
abstract class KotlinWebLinkSerialization : BuildService<BuildServiceParameters.None>

internal const val KOTLIN_WEB_LINK_SERIALIZATION = "codexAgentKotlinWebLinkSerialization"

fun Project.serializeKotlinWebLinks() {
    val service = gradle.sharedServices.registerIfAbsent(
        KOTLIN_WEB_LINK_SERIALIZATION, KotlinWebLinkSerialization::class.java,
    ) { maxParallelUsages.set(1) }
    tasks.withType(KotlinJsIrLink::class.java).configureEach { usesService(service) }
}
