plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.nightfury.jarvis"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.nightfury.jarvis"
        minSdk = 29
        targetSdk = 35
        versionCode = (System.getenv("GITHUB_RUN_NUMBER") ?: "1").toInt()
        versionName = "0.1.${System.getenv("GITHUB_RUN_NUMBER") ?: "0"}"
    }

    // A fixed key so each new build installs over the previous one.
    signingConfigs {
        create("shared") {
            storeFile = rootProject.file("keystore/jarvis.jks")
            storePassword = "jarvisapp"
            keyAlias = "jarvis"
            keyPassword = "jarvisapp"
        }
    }

    buildTypes {
        getByName("release") {
            isMinifyEnabled = false
            signingConfig = signingConfigs.getByName("shared")
        }
        getByName("debug") {
            signingConfig = signingConfigs.getByName("shared")
        }
    }

    // Two versions of the same app. "standard" asks for nothing Play Protect's fraud protection blocks, so it
    // installs from a browser or file manager. "sms" adds READ_SMS for automatic money memory; Play Protect
    // blocks that one when sideloaded in India, so it's for installing from a computer with adb.
    buildFeatures {
        buildConfig = true
    }
    flavorDimensions += "sms"
    productFlavors {
        create("standard") {
            dimension = "sms"
            buildConfigField("boolean", "SMS", "false")
        }
        create("sms") {
            dimension = "sms"
            buildConfigField("boolean", "SMS", "true")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
    lint {
        checkReleaseBuilds = false
        abortOnError = false
    }
}
