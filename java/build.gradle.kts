plugins {
    id("com.gradleup.shadow") version "9.6.1" apply false
}

val riftVersion = file("../VERSION").readText().trim()
subprojects {
    group = "io.github.jotrorox.rift"
    version = riftVersion
    apply(plugin = "java-library")
    providers.environmentVariable("RIFT_JAVA_BUILD_DIR").orNull?.let {
        layout.buildDirectory.set(file(it).resolve(name))
    }
    extensions.configure<JavaPluginExtension> {
        toolchain.languageVersion.set(JavaLanguageVersion.of(21))
        withSourcesJar()
    }
    tasks.withType<JavaCompile>().configureEach {
        options.encoding = "UTF-8"
        options.release = 21
        options.compilerArgs.addAll(listOf("-Xlint:all,-serial,-processing", "-Werror"))
    }
    tasks.withType<Jar>().configureEach {
        archiveBaseName.set("rift-${project.name}")
    }
    dependencies {
        add("testImplementation", platform("org.junit:junit-bom:6.1.3"))
        add("testImplementation", "org.junit.jupiter:junit-jupiter")
        add("testRuntimeOnly", "org.junit.platform:junit-platform-launcher")
    }
    tasks.withType<Test>().configureEach {
        useJUnitPlatform()
        systemProperty("rift.fixtures", rootDir.resolve("../tests/fixtures/permissions").absolutePath)
    }
}
