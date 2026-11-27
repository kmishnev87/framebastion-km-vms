pluginManagement {
    repositories { google(); mavenCentral(); gradlePluginPortal() }
}
dependencyResolutionManagement {
    repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS)
    repositories { google(); mavenCentral() }
}
rootProject.name = "KMVMSAndroid"
include(":core", ":app")
if (providers.gradleProperty("kmvms.embeddedPushSource").isPresent) {
    include(":embeddedPushRelink")
    project(":embeddedPushRelink").projectDir = file("third_party/unifiedpush/relink")
}
