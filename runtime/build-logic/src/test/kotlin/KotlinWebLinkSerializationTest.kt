import java.io.File
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue
import org.gradle.testfixtures.ProjectBuilder

class KotlinWebLinkSerializationTest {
    @Test
    fun `Kotlin web links share one service that admits a single link at a time`() {
        val project = ProjectBuilder.builder().build()
        project.serializeKotlinWebLinks()
        project.serializeKotlinWebLinks()
        val registration = project.gradle.sharedServices.registrations.getByName(KOTLIN_WEB_LINK_SERIALIZATION)
        assertEquals(1, registration.maxParallelUsages.get())
        assertEquals(1, project.gradle.sharedServices.registrations.count { it.name == KOTLIN_WEB_LINK_SERIALIZATION })
    }

    @Test
    fun `the Runtime project serializes its Kotlin web links`() {
        val source = File("../../codex-agent-runtime-desktop/build.gradle.kts").readText()
        assertEquals(1, Regex("""(?m)^serializeKotlinWebLinks\(\)$""").findAll(source).count())
    }
}
