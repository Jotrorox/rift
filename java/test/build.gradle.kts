plugins { `java-library` }

description = "In-memory Rift permissions, network and messaging services for plugin tests"

dependencies {
    api(project(":api"))
    implementation(project(":client"))
    // Only the optional MockBukkitPermissions helper needs these APIs.
    for (dep in listOf(
        "io.papermc.paper:paper-api:1.21.11-R0.1-SNAPSHOT",
        "org.mockbukkit.mockbukkit:mockbukkit-v1.21:4.116.3",
    )) {
        compileOnly(dep)
        testImplementation(dep)
    }
}
