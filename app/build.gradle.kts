import org.gradle.internal.os.OperatingSystem

plugins {
    id("com.android.application")
    id("com.chaquo.python")
}

val abiList = (project.findProperty("abis") as? String ?: "arm64-v8a")
    .split(",").map { it.trim() }.filter { it.isNotEmpty() }

// 发布签名只从当前构建进程环境读取；密码、私钥路径不写入工程或 local.properties。
val releaseStorePath = System.getenv("CLOUDDISC_KEYSTORE").orEmpty()
val releaseStorePassword = System.getenv("CLOUDDISC_STORE_PASSWORD").orEmpty()
val releaseKeyAlias = System.getenv("CLOUDDISC_KEY_ALIAS").orEmpty()
val releaseKeyPassword = System.getenv("CLOUDDISC_KEY_PASSWORD").orEmpty()

android {
    namespace = "com.clouddisc.android"
    compileSdk = 37

    defaultConfig {
        applicationId = "com.clouddisc.android"
        minSdk = 31
        targetSdk = 37
        versionCode = 21
        versionName = "2.6.2"
        ndk { abiFilters += abiList }
        testInstrumentationRunner = "com.clouddisc.android.MediaStorePublisherInstrumentedTest"
        buildConfigField("String", "API_BASE", "\"http://127.0.0.1:18765\"")
        buildConfigField("String", "BUILD_ABI", "\"${abiList.joinToString(",")}\"")
    }

    signingConfigs {
        if (releaseStorePath.isNotBlank()) {
            create("release") {
                storeFile = file(releaseStorePath)
                storePassword = releaseStorePassword
                keyAlias = releaseKeyAlias
                keyPassword = releaseKeyPassword
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            isShrinkResources = false
            if (releaseStorePath.isNotBlank()) {
                signingConfig = signingConfigs.getByName("release")
            }
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
        }
        debug {
            applicationIdSuffix = ".debug"
            versionNameSuffix = "-debug"
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    buildFeatures { buildConfig = true }
    packaging { jniLibs { useLegacyPackaging = true } }
    sourceSets.getByName("main").jniLibs.srcDir("src/main/jniLibs")
}

chaquopy {
    defaultConfig {
        version = "3.13"
        if (OperatingSystem.current().isWindows) {
            buildPython("python")
        } else {
            buildPython("python3")
        }
        pyc { src = true }
    }
}
