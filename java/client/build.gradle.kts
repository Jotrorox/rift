plugins {
    `java-library`
    id("com.gradleup.shadow")
}

dependencies {
    api(project(":api"))
    implementation("tech.kwik:kwik:0.12.2")
    implementation("tech.kwik:agent15:4.0")
}

tasks.shadowJar {
    filesMatching("META-INF/services/**") { duplicatesStrategy = DuplicatesStrategy.INCLUDE }
    mergeServiceFiles()
}
tasks.assemble { dependsOn(tasks.shadowJar) }
