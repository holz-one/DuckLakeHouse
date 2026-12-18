plugins {
    id("com.android.application") version "9.5.3"
}

android {
    namespace = "one.holz.warehouseupload"
    compileSdk = 36
    buildToolsVersion = "36.0.0"
    defaultConfig {
        applicationId = "one.holz.warehouseupload"
        minSdk = 26
        targetSdk = 36
        versionCode = 1
        versionName = "1.0"
    }
    // build.sh gives the key that signs the app. Updates must be signed with the same key.
    val keystore = System.getenv("WAREHOUSE_KEYSTORE")
    if (keystore != null) {
        signingConfigs.create("release") {
            storeFile = file(keystore)
            storePassword = System.getenv("WAREHOUSE_KEYSTORE_PASSWORD")
            keyAlias = "warehouse-upload"
            keyPassword = System.getenv("WAREHOUSE_KEYSTORE_PASSWORD")
        }
    }
    buildTypes {
        release {
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"))
            if (keystore != null) signingConfig = signingConfigs.getByName("release")
        }
    }
    testOptions.unitTests.isReturnDefaultValues = true
}

dependencies {
    testImplementation("junit:junit:4.13.2")
}
