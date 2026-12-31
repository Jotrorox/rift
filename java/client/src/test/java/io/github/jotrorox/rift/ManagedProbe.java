package io.github.jotrorox.rift;

import io.github.jotrorox.rift.messaging.MessagingClient;
import io.github.jotrorox.rift.network.client.NetworkClient;
import io.github.jotrorox.rift.permissions.client.PermissionsClient;
import io.github.jotrorox.rift.permissions.client.Protocol;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;

/** Launched directly by Rift's supervisor without configuration files or a static login. */
public final class ManagedProbe {
    private ManagedProbe() {}

    public static void main(String[] args) throws Exception {
        int port = Integer.parseInt(System.getenv("RIFT_SERVER_PORT"));
        String[] addresses = System.getenv("RIFT_BUS_ADDRESSES").split(",");
        if (addresses.length != 2 || !addresses[0].equals(System.getenv("RIFT_BUS_ADDRESS"))) {
            throw new AssertionError("missing broker failover targets");
        }
        try (var socket = new ServerSocket(port, 4, InetAddress.getByName("127.0.0.1"));
                var bus = MessagingClient.builder().fromEnvironment().build();
                var permissions = PermissionsClient.builder().messaging(bus).fromEnvironment().build()) {
            bus.connected().get(15, TimeUnit.SECONDS);
            var network = NetworkClient.builder().messaging(bus).fromEnvironment().build();
            if (socket.getLocalPort() != port || !network.localServer().equals(permissions.server())
                    || !network.localGroup().equals(permissions.group()) || System.getenv("RIFT_ADMIN_TOKEN") != null) {
                throw new AssertionError("incorrect managed identity");
            }
            String name = network.localServer();
            String inbox = MessagingClient.privateInbox(name, "check");
            var result = new CompletableFuture<String>();
            var sub = bus.subscribe(inbox, null, msg -> result.complete(msg.text())).join();
            bus.publish(inbox, name.getBytes(StandardCharsets.UTF_8)).join();
            if (!result.get(5, TimeUnit.SECONDS).equals(name)) throw new AssertionError("bad inbox");
            sub.close();
            var props = Map.of("sdk", "java", "group", network.localGroup().orElse("none"));
            if (!network.reportState("LIVE", props, false).join().server().equals(name)) {
                throw new AssertionError("wrong report owner");
            }
            var entry = new Protocol.RegisteredPermission("managed.java", "Managed probe",
                    Protocol.PermissionDefault.FALSE, "sdk");
            if (permissions.hello().join().protocol() != 1
                    || permissions.registerPermissions(List.of(entry)).join() != 1) {
                throw new AssertionError("managed grants");
            }
            var console = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
            for (String line; (line = console.readLine()) != null && !line.equals("stop"); ) {
                // Follow the same shutdown protocol as a managed Java server.
            }
        }
    }
}
