import java.security.MessageDigest
import java.util.HexFormat
import org.gradle.api.artifacts.component.ModuleComponentIdentifier

plugins {
    id("com.android.application")
    kotlin("android")
    id("org.jetbrains.kotlin.plugin.compose")
}

val upstreamEmbeddedPush = "org.unifiedpush.android:embedded-fcm-distributor:3.1.0"
val localEmbeddedPush = providers.gradleProperty("kmvms.embeddedPushSource").isPresent
val pushMaterials = layout.projectDirectory.dir("src/main/assets/third-party/unifiedpush")
val pushDigests = mapOf(
    "LGPL-2.1.txt" to "620e35bd6e6066ee0376391296ff595459584fe135853d8f60434d38693f06cb",
    "APACHE-2.0-connector.txt" to "65e7ce63d83ef0a5aa7b8a568f0524b7d0943179257f4ba086c4a126d57f08fa",
    // AAPT transparently unpacks files ending in .gz and removes that suffix.
    "embedded-fcm-distributor-3.1.0-source.tgz" to "57db25d6e1b06ea5e373209e3bb44b65cd5909f4fc863a45398577a8e34ff3a4",
)
fun verifyPushInput(file: File, expected: String) {
    val actual = HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(file.readBytes()))
    check(actual == expected) { "Unreviewed UnifiedPush input: ${file.name}" }
}
val verifyEmbeddedPush = tasks.register("verifyEmbeddedPushMaterials") {
    inputs.files(pushDigests.keys.map { pushMaterials.file(it) })
    inputs.file(pushMaterials.file("NOTICE.txt"))
    doLast { pushDigests.forEach { (name, sha256) -> verifyPushInput(pushMaterials.file(name).asFile, sha256) } }
}

android {
    namespace = "ru.kmvms.mobile"
    compileSdk = 36
    buildToolsVersion = "36.0.0"
    defaultConfig {
        applicationId = "ru.kmvms.mobile"
        minSdk = 26
        targetSdk = 36
        versionCode = providers.gradleProperty("kmvms.versionCode").orElse("819").get().toInt()
        versionName = providers.gradleProperty("kmvms.versionName").orElse("0.8.19").get()
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }
    signingConfigs {
        create("official") {
            val signingFile = providers.environmentVariable("KMVMS_ANDROID_KEYSTORE").orNull
            if (signingFile != null) {
                storeFile = file(signingFile)
                storePassword = providers.environmentVariable("KMVMS_ANDROID_STORE_PASSWORD").orNull
                keyAlias = "km-vms-mobile"
                keyPassword = providers.environmentVariable("KMVMS_ANDROID_STORE_PASSWORD").orNull
            }
        }
    }
    buildTypes {
        debug { applicationIdSuffix = ".debug"; versionNameSuffix = "-development" }
        release {
            signingConfig = signingConfigs.getByName("official")
            isMinifyEnabled = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
        }
    }
    buildFeatures { compose = true; buildConfig = true }
    compileOptions { sourceCompatibility = JavaVersion.VERSION_17; targetCompatibility = JavaVersion.VERSION_17 }
    packaging { resources.excludes += "/META-INF/{AL2.0,LGPL2.1}" }
}

// Local relinking must not create an official release or reuse its signing key.
androidComponents.beforeVariants(androidComponents.selector().withBuildType("release")) {
    if (localEmbeddedPush) it.enable = false
}
androidComponents.onVariants(androidComponents.selector().withBuildType("release")) { variant ->
    val bundledAar = configurations.getByName("${variant.name}RuntimeClasspath").incoming.artifactView {
        componentFilter {
            it is ModuleComponentIdentifier && it.group == "org.unifiedpush.android" &&
                it.module == "embedded-fcm-distributor" && it.version == "3.1.0"
        }
    }.files
    verifyEmbeddedPush.configure {
        inputs.files(bundledAar)
        doLast {
            verifyPushInput(bundledAar.singleFile, "a2e730e33c54a5d59141ac6657b6969375c91e27f64ae9299fab2275e4707291")
        }
    }
}
kotlin { compilerOptions { jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17) } }

tasks.matching { it.name == "preBuild" }.configureEach { dependsOn(verifyEmbeddedPush) }

tasks.matching { it.name == "validateSigningRelease" }.configureEach {
    doFirst {
        check(providers.environmentVariable("KMVMS_ANDROID_KEYSTORE").isPresent &&
            providers.environmentVariable("KMVMS_ANDROID_STORE_PASSWORD").isPresent) {
            "Official release signing requires the owner's private Android keystore. Debug signing is never a fallback."
        }
    }
}

dependencies {
    implementation(project(":core"))
    implementation("androidx.core:core-ktx:1.17.0")
    implementation("androidx.activity:activity-compose:1.11.0")
    implementation("androidx.lifecycle:lifecycle-viewmodel-compose:2.9.4")
    implementation("androidx.lifecycle:lifecycle-runtime-compose:2.9.4")
    implementation(platform("androidx.compose:compose-bom:2025.10.01"))
    implementation("androidx.compose.ui:ui")
    implementation("androidx.compose.ui:ui-tooling-preview")
    implementation("androidx.compose.foundation:foundation")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.material:material-icons-core")
    implementation("com.caverock:androidsvg-aar:1.4")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.10.2")
    implementation("androidx.work:work-runtime-ktx:2.10.5")
    implementation("org.unifiedpush.android:connector:3.3.5")
    if (localEmbeddedPush) {
        implementation(project(":embeddedPushRelink"))
    } else {
        implementation(upstreamEmbeddedPush) {
            version { strictly("3.1.0") }
        }
    }
    implementation("androidx.media3:media3-exoplayer:1.8.0")
    implementation("androidx.media3:media3-exoplayer-hls:1.8.0")
    implementation("androidx.media3:media3-datasource-okhttp:1.8.0")
    implementation("androidx.media3:media3-ui:1.8.0")
    debugImplementation("androidx.compose.ui:ui-tooling")
    debugImplementation("androidx.compose.ui:ui-test-manifest")
    testImplementation("junit:junit:4.13.2")
    testImplementation("com.squareup.okhttp3:mockwebserver:4.12.0")
    testImplementation("org.jetbrains.kotlinx:kotlinx-coroutines-test:1.10.2")
    testImplementation("org.json:json:20250517")
    androidTestImplementation(platform("androidx.compose:compose-bom:2025.10.01"))
    androidTestImplementation("androidx.compose.ui:ui-test-junit4")
    androidTestImplementation("androidx.test.ext:junit:1.3.0")
    androidTestImplementation("androidx.test:runner:1.7.0")
    androidTestImplementation("com.squareup.okhttp3:mockwebserver:4.12.0")
}
