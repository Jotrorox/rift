package io.github.jotrorox.rift.permissions.paper;

import io.github.jotrorox.rift.permissions.RiftPermissions;
import java.util.UUID;
import net.kyori.adventure.text.Component;
import org.bukkit.command.Command;
import org.bukkit.command.CommandExecutor;
import org.bukkit.command.CommandSender;
import org.bukkit.command.ConsoleCommandSender;
import org.bukkit.entity.Player;
import org.bukkit.plugin.Plugin;

/** Delegate parsing, permission checks, edits and audit logging to the proxy. */
final class PermsCommand implements CommandExecutor {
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
            sender.sendMessage("Only a player or the server console can run this command.");
            return true;
        }
        permissions.command(actor, String.join(" ", args)).whenComplete((reply, failure) -> {
            if (!plugin.isEnabled()) {
                return;
            }
            // Legacy string delivery turns permission nodes such as build.place
            // into clickable web links. Command output is always literal text.
            Component text = Component.text(failure == null ? reply.text()
                    : "Rift did not accept this request. Check the bus grants and connection.");
            if (sender instanceof Player player) {
                player.getScheduler().run(plugin, task -> player.sendMessage(text), null);
            } else {
                plugin.getServer().getGlobalRegionScheduler().run(plugin, task -> sender.sendMessage(text));
            }
        });
        return true;
    }
}
