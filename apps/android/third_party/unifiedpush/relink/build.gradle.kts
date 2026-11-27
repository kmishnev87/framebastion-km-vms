import org.jetbrains.kotlin.gradle.dsl.JvmTarget
import org.jetbrains.kotlin.gradle.dsl.KotlinVersion

plugins {
    id("com.android.library")
    kotlin("android")
}

// A user-supplied copy of the source tree, not a rebuild of the published AAR.
val upstream = rootProject.file(providers.gradleProperty("kmvms.embeddedPushSource").get())
val module = upstream.resolve("embedded_fcm_distributor")
val source = module.resolve("src/main")
check(source.resolve("AndroidManifest.xml").isFile && source.resolve("java").isDirectory) {
    "Set kmvms.embeddedPushSource to the extracted Embedded FCM Distributor source tree."
}

android {
    namespace = "org.unifiedpush.android.embedded_fcm_distributor"
    compileSdk = 36
    buildToolsVersion = "36.0.0"
    defaultConfig {
        minSdk = 26
        consumerProguardFiles(module.resolve("consumer-rules.pro"))
    }
    sourceSets.named("main") {
        manifest.srcFile(source.resolve("AndroidManifest.xml"))
        java.setSrcDirs(listOf(source.resolve("java")))
    }
    compileOptions { sourceCompatibility = JavaVersion.VERSION_1_8; targetCompatibility = JavaVersion.VERSION_1_8 }
    buildFeatures { buildConfig = false }
}
kotlin {
    compilerOptions {
        jvmTarget.set(JvmTarget.JVM_1_8)
        languageVersion.set(KotlinVersion.KOTLIN_2_1)
    }
}

dependencies {
    implementation("org.jetbrains.kotlin:kotlin-stdlib:2.3.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-core-jvm:1.10.2")
    compileOnly("androidx.annotation:annotation-jvm:1.9.1")
}
