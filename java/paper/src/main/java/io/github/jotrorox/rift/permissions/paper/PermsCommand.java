package io.github.jotrorox.rift.permissions.paper;

import io.github.jotrorox.rift.permissions.CommandReply;
import io.github.jotrorox.rift.permissions.GroupInfo;
import io.github.jotrorox.rift.permissions.PermissionException;
import io.github.jotrorox.rift.permissions.PermissionTimeoutException;
import io.github.jotrorox.rift.permissions.RiftPermissions;
import io.github.jotrorox.rift.permissions.Tristate;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.Locale;
import java.util.UUID;
import java.util.concurrent.CompletionException;
import java.util.concurrent.TimeoutException;
import java.util.stream.Stream;
import net.kyori.adventure.text.Component;
import net.kyori.adventure.text.format.NamedTextColor;
import net.kyori.adventure.text.serializer.gson.GsonComponentSerializer;
import org.bukkit.command.Command;
import org.bukkit.command.CommandSender;
import org.bukkit.command.ConsoleCommandSender;
import org.bukkit.command.TabExecutor;
import org.bukkit.entity.Player;
import org.bukkit.permissions.Permission;
import org.bukkit.plugin.Plugin;

/** The proxy authorizes, executes and audits every command. Completions use only local data. */
final class PermsCommand implements TabExecutor {
    private final Plugin plugin;
    private final RiftPermissions permissions;

    PermsCommand(Plugin plugin, RiftPermissions permissions) {
        this.plugin = plugin;
        this.permissions = permissions;
    }

    @Override
    public boolean onCommand(CommandSender sender, Command command, String label, String[] args) {
        UUID actor;
        if (sender instanceof Player player) {
            actor = player.getUniqueId();
        } else if (sender instanceof ConsoleCommandSender) {
            actor = null;
        } else {
            sender.sendMessage(Component.text("Only a player or the server console can run this command.",
                    NamedTextColor.RED));
            return true;
        }
        permissions.command(actor, Arrays.asList(args)).whenComplete((reply, failure) -> {
            if (!plugin.isEnabled()) return;
            Component text = message(reply, failure);
            if (sender instanceof Player player) {
                player.getScheduler().run(plugin, task -> player.sendMessage(text), null);
            } else {
                plugin.getServer().getGlobalRegionScheduler().run(plugin, task -> sender.sendMessage(text));
            }
        });
        return true;
    }

    static Component message(CommandReply reply, Throwable failure) {
        if (failure != null) {
            while (failure instanceof CompletionException && failure.getCause() != null) failure = failure.getCause();
            String detail = switch (failure) {
                case PermissionTimeoutException ignored -> timeout();
                case TimeoutException ignored -> timeout();
                case PermissionException refused -> "Rift refused the command. " + refused.getMessage();
                default -> "Cannot reach the Rift proxy. Check the bus connection.";
            };
            return Component.text(detail, NamedTextColor.RED);
        }
        if (reply.component() != null) {
            try {
                return GsonComponentSerializer.gson().deserialize(reply.component());
            } catch (RuntimeException ignored) {
                // Older clients may not support all component fields.
            }
        }
        // Never send a legacy string. Bukkit can turn nodes such as build.place into links.
        return Component.text(reply.text(), reply.accepted() ? NamedTextColor.GREEN : NamedTextColor.RED);
    }

    private static String timeout() {
        return "Rift did not answer in time. The command may still apply. Check the audit log before retrying.";
    }

    // One entry per authorization path. File import and export are local-only proxy operations.
    private record Verb(String root, String branch, String action) {
        String grant() {
            return "rift.perms." + root + (branch.isEmpty() ? "" : "." + branch)
                    + (action.isEmpty() ? "" : "." + action);
        }
    }

    private static final List<Verb> VERBS = verbs();

    private static List<Verb> verbs() {
        List<Verb> result = new ArrayList<>();
        for (String root : List.of("help", "check", "trace", "meta", "compiled", "listgroups", "listtracks",
                "search", "log", "doctor", "registered", "backends", "sync", "sweep", "bulk")) {
            result.add(new Verb(root, "", ""));
        }
        for (String branch : List.of("info", "clear", "create", "delete", "append", "insert", "remove")) {
            result.add(new Verb("track", branch, ""));
        }
        for (String root : List.of("user", "group")) {
            boolean user = root.equals("user");
            for (String branch : user ? List.of("info", "clear", "promote", "demote")
                    : List.of("info", "clear", "create", "delete", "setweight", "setdisplayname", "listmembers")) {
                result.add(new Verb(root, branch, ""));
            }
            for (String action : List.of("check", "info", "set", "unset", "settemp", "unsettemp", "clear")) {
                result.add(new Verb(root, "permission", action));
            }
            for (String action : List.of("info", "add", "addtemp", "set", "deny", "remove", "clear")) {
                result.add(new Verb(root, "parent", action));
            }
            if (user) result.add(new Verb(root, "parent", "switchprimarygroup"));
            for (String action : List.of("info", "set", "settemp", "unset", "setprefix", "setsuffix",
                    "settempprefix", "settempsuffix", "removeprefix", "removesuffix", "clear")) {
                result.add(new Verb(root, "meta", action));
            }
        }
        return List.copyOf(result);
    }

    @Override
    public List<String> onTabComplete(CommandSender sender, Command command, String label, String[] args) {
        if (!(sender instanceof ConsoleCommandSender || sender instanceof Player) || args.length > 6) return List.of();
        String last = args.length == 0 ? "" : args[args.length - 1].toLowerCase(Locale.ROOT);
        // Resolve grants before consulting a directory, including for partly typed commands.
        Stream<Verb> allowed = VERBS.stream().filter(v -> args.length < 2 || v.root.equalsIgnoreCase(args[0]))
                .filter(v -> args.length < 4 || v.branch.equalsIgnoreCase(args[2]))
                .filter(v -> args.length < 5 || v.action.equalsIgnoreCase(args[3]))
                .filter(v -> !(sender instanceof Player p) || permissions.check(p, v.grant()) == Tristate.TRUE);
        Stream<String> options = switch (args.length) {
            case 0, 1 -> allowed.map(Verb::root);
            case 2 -> allowed.findFirst().stream().flatMap(v -> switch (v.root) {
                case "user", "check", "trace", "meta", "compiled" -> plugin.getServer().getOnlinePlayers().stream()
                        .filter(p -> !(sender instanceof Player viewer) || viewer.canSee(p)).map(Player::getName);
                case "group" -> groups();
                case "search" -> nodes();
                default -> Stream.empty();
            });
            case 3 -> args[0].equalsIgnoreCase("check") || args[0].equalsIgnoreCase("trace")
                    ? allowed.findFirst().stream().flatMap(v -> nodes()) : allowed.map(Verb::branch);
            case 4 -> allowed.flatMap(v -> v.root.equals("track")
                    && List.of("append", "insert", "remove", "create").contains(v.branch)
                    ? groups() : Stream.of(v.action));
            case 5 -> allowed.flatMap(v -> switch (v.branch) {
                case "permission" -> v.action.equals("info") || v.action.equals("clear") ? Stream.empty() : nodes();
                case "parent" -> v.action.equals("info") || v.action.equals("clear") ? Stream.empty() : groups();
                default -> Stream.empty();
            });
            case 6 -> allowed.filter(v -> v.branch.equals("permission")
                    && (v.action.equals("set") || v.action.equals("settemp"))).flatMap(v -> Stream.of("true", "false"));
            default -> Stream.empty();
        };
        return options.filter(s -> !s.isEmpty() && s.toLowerCase(Locale.ROOT).startsWith(last))
                .distinct().limit(100).toList();
    }

    private Stream<String> groups() {
        return permissions.groups().stream().map(GroupInfo::name);
    }

    private Stream<String> nodes() {
        return Stream.concat(Stream.of("*"), plugin.getServer().getPluginManager().getPermissions()
                .stream().map(Permission::getName));
    }
}
