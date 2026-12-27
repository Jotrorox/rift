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

// A self-contained Maven repository for releases, plus an optional GitHub Packages mirror.
val releaseRepository = providers.environmentVariable("RIFT_JAVA_BUILD_DIR")
    .map { file(it).resolve("maven") }
    .orElse(layout.buildDirectory.dir("maven").map { it.asFile })

subprojects {
    apply(plugin = "maven-publish")
    extensions.configure<JavaPluginExtension> { withJavadocJar() }
    tasks.withType<Javadoc>().configureEach {
        (options as StandardJavadocDocletOptions).apply {
            encoding = "UTF-8"
            addBooleanOption("Xdoclint:all,-missing", true)
            addBooleanOption("quiet", true)
        }
    }
    extensions.configure<PublishingExtension> {
        publications.create<MavenPublication>("maven") {
            artifactId = "rift-${project.name}"
            if (project.name == "paper") {
                // Paper loads a standalone plugin. Its dependencies are already bundled.
                project.pluginManager.withPlugin("com.gradleup.shadow") {
                    artifact(project.tasks.named("shadowJar"))
                }
                artifact(project.tasks.named("sourcesJar"))
                artifact(project.tasks.named("javadocJar"))
            } else {
                from(project.components["java"])
            }
            pom {
                name = artifactId
                description = provider { project.description ?: "Rift ${project.name} for Java 21" }
                url = "https://github.com/Jotrorox/rift"
                licenses {
                    license {
                        name = "BSD-2-Clause"
                        url = "https://opensource.org/license/bsd-2-clause"
                    }
                }
                scm {
                    url = "https://github.com/Jotrorox/rift"
                    connection = "scm:git:https://github.com/Jotrorox/rift.git"
                }
            }
        }
        repositories {
            maven {
                name = "release"
                url = uri(releaseRepository.get())
            }
            providers.environmentVariable("GITHUB_REPOSITORY").orNull?.let { repo ->
                maven {
                    name = "GitHubPackages"
                    url = uri("https://maven.pkg.github.com/$repo")
                    credentials(PasswordCredentials::class)
                }
            }
        }
    }
}
