plugins { kotlin("jvm") version "2.2.21" }
repositories { mavenCentral() }
dependencies {
    implementation("org.jetbrains.kotlinx:kotlinx-serialization-json:1.9.0")
    testImplementation("org.junit.jupiter:junit-jupiter:5.13.4")
    testRuntimeOnly("org.junit.platform:junit-platform-launcher")
}
tasks.test {
    useJUnitPlatform()
    outputs.upToDateWhen { false }
    systemProperty("driver.classpath", classpath.asPath)
    testLogging { events("passed", "failed", "skipped") }
}
