plugins {
  alias(libs.plugins.android.application)
}

val baseUrl = (project.findProperty("OM_BASE_URL") as String?)
  ?.trim()
  ?.trimEnd('/')
  ?: "https://omchecklist.solargenerationtracker.com"

android {
  namespace = "com.solargenerationtracker.omchecklist"
  compileSdk = 35

  defaultConfig {
    applicationId = "com.solargenerationtracker.omchecklist"
    minSdk = 26
    targetSdk = 35
    versionCode = 1
    versionName = "1.0.0"

    buildConfigField("String", "BASE_URL", "\"$baseUrl\"")
  }

  buildTypes {
    debug {
      isDebuggable = true
    }
    release {
      isMinifyEnabled = true
      isShrinkResources = true
      proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
    }
  }

  compileOptions {
    sourceCompatibility = JavaVersion.VERSION_17
    targetCompatibility = JavaVersion.VERSION_17
  }

  buildFeatures {
    buildConfig = true
    aidl = false
    shaders = false
  }

  packaging {
    resources {
      excludes += "/META-INF/{AL2.0,LGPL2.1}"
    }
  }
}

kotlin {
  jvmToolchain(17)
}

dependencies {
  implementation(libs.androidx.core.ktx)
  implementation(libs.androidx.appcompat)
  implementation(libs.androidx.activity.ktx)
  implementation(libs.androidx.swiperefreshlayout)
  implementation(libs.androidx.core.splashscreen)

  testImplementation(libs.junit)
}
