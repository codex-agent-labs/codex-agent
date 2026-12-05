pluginManagement {
    repositories {
        // kotlin-dsl exists only on the Gradle Plugin Portal. Gradle stops at a refusing repository instead of
        // trying the next, so a Maven Central throttle (HTTP 429) on its marker failed plugin resolution (S65, S66).
        exclusiveContent {
            forRepository { gradlePluginPortal() }
            filter {
                includeGroup("org.gradle.kotlin")
                includeGroup("org.gradle.kotlin.kotlin-dsl")
            }
        }
        google()
        mavenCentral()
        gradlePluginPortal()
    }
}

dependencyResolutionManagement {
    repositories {
        google()
        mavenCentral()
        gradlePluginPortal()
    }
    versionCatalogs {
        create("libs") {
            from(files("../libs.versions.toml"))
        }
    }
}

rootProject.name = "build-logic"
