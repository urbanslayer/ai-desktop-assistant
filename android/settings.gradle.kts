pluginManagement {
    repositories {
        google()
        mavenCentral()
        gradlePluginPortal()
    }
}
dependencyResolutionManagement {
    repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS)
    repositories {
        google()
        mavenCentral()
    }
}
rootProject.name = "riko-android"
include(":app")
// MA2: vendored Sendspin player library (third_party/sendspin/README.md)
include(":sendspin-shared", ":sendspin-player")
project(":sendspin-shared").projectDir = file("third_party/sendspin/shared")
project(":sendspin-player").projectDir = file("third_party/sendspin/player")
