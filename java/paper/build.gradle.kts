plugins {
    `java-library`
    id("com.gradleup.shadow")
}

dependencies {
    implementation(project(":client"))
    testImplementation(project(":test"))
    for (api in listOf("com.github.MilkBowl:VaultAPI:1.7.1", "me.clip:placeholderapi:2.12.3")) {
        compileOnly(api) { isTransitive = false }
        testImplementation(api) { isTransitive = false }
    }
    compileOnly("io.papermc.paper:paper-api:1.21.11-R0.1-SNAPSHOT")
    testImplementation("io.papermc.paper:paper-api:1.21.11-R0.1-SNAPSHOT")
    testImplementation("org.mockbukkit.mockbukkit:mockbukkit-v1.21:4.116.3")
}

tasks.processResources {
    val version = project.version.toString()
    inputs.property("version", version)
    filesMatching("plugin.yml") { expand("version" to version) }
}

tasks.shadowJar {
    archiveBaseName.set("RiftPerms")
    archiveClassifier.set("")
    val lib = "io.github.jotrorox.rift.permissions.paper.lib"
    relocate("tech.kwik", "$lib.kwik")
    relocate("at.favre.lib", "$lib.favre")
    relocate("io.whitfin", "$lib.whitfin")
    filesMatching("META-INF/services/**") { duplicatesStrategy = DuplicatesStrategy.INCLUDE }
    mergeServiceFiles()
}

tasks.jar { archiveClassifier.set("plain") }
tasks.assemble { dependsOn(tasks.shadowJar) }

// tests/permissions_backends.py provisions an isolated broker and temporary CA.
// Run this fixture with test-only Bukkit, Vault and PlaceholderAPI on the classpath.
tasks.register<JavaExec>("interop") {
    dependsOn(tasks.testClasses)
    classpath = sourceSets.test.get().runtimeClasspath
    mainClass.set("io.github.jotrorox.rift.permissions.paper.InteropProbe")
    workingDir = layout.buildDirectory.dir("interop").get().asFile
    doFirst { workingDir.mkdirs() }
}
