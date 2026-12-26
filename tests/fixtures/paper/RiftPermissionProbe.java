package rift.tests;

import java.util.Objects;
import org.bukkit.entity.Player;
import org.bukkit.plugin.java.JavaPlugin;

/** Check the public Bukkit API from outside the permission adapter. */
public final class RiftPermissionProbe extends JavaPlugin {
    @Override public void onEnable() {
        Objects.requireNonNull(getCommand("riftlocalcheck")).setExecutor((sender, command, label, args) -> {
            if (sender instanceof Player player) {
                sender.sendMessage("local " + player.getUniqueId() + " build=" + player.hasPermission("build.place")
                        + " world=" + player.hasPermission("world.enter")
                        + " missing=" + player.hasPermission("rift.missing"));
            }
            return true;
        });
    }
}
