plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// Version comes from the release tag (android-v1.2.3 -> 1.2.3); local/dev builds are 0.0.0-dev.
val wsVersion: String = System.getenv("WAVESHELF_VERSION") ?: "0.0.0-dev"
fun versionCodeFor(v: String): Int {
    val p = v.substringBefore("-").split(".").map { it.toIntOrNull() ?: 0 } + listOf(0, 0, 0)
    val code = p[0] * 10000 + p[1] * 100 + p[2]
    return if (code == 0) 1 else code
}
val keystoreFile: String? = System.getenv("WAVESHELF_KEYSTORE_FILE")

android {
    namespace = "com.cadicarp.waveshelf"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.cadicarp.waveshelf"
        minSdk = 26
        targetSdk = 35
        versionCode = versionCodeFor(wsVersion)
        versionName = wsVersion
    }

    signingConfigs {
        if (keystoreFile != null) {
            create("release") {
                storeFile = file(keystoreFile)
                storePassword = System.getenv("WAVESHELF_KEYSTORE_PASSWORD")
                keyAlias = "waveshelf"
                keyPassword = System.getenv("WAVESHELF_KEYSTORE_PASSWORD")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            // Real releases are signed with the Waveshelf key; test builds fall back to the debug key.
            signingConfig = if (keystoreFile != null) signingConfigs.getByName("release") else signingConfigs.getByName("debug")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
    buildFeatures { buildConfig = true }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.activity:activity-ktx:1.9.3")
    implementation("androidx.media3:media3-exoplayer:1.5.1")
    implementation("androidx.media3:media3-session:1.5.1")
}
