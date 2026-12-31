package rift.tests;

import java.util.Objects;
import org.bukkit.entity.Player;
import org.bukkit.event.EventHandler;
import org.bukkit.event.Listener;
import org.bukkit.event.player.PlayerJoinEvent;
import org.bukkit.plugin.java.JavaPlugin;
import org.spigotmc.event.player.PlayerSpawnLocationEvent;

/** Check the public Bukkit API from outside the permission adapter. */
public final class RiftPermissionProbe extends JavaPlugin implements Listener {
    @EventHandler
    @SuppressWarnings({"deprecation", "removal"})
    public void onSpawn(PlayerSpawnLocationEvent event) {
        getLogger().info("before join build=" + event.getPlayer().hasPermission("build.place"));
    }

    @EventHandler
    public void onJoin(PlayerJoinEvent event) {
        getLogger().info("at join build=" + event.getPlayer().hasPermission("build.place"));
    }

    @Override public void onEnable() {
        getServer().getPluginManager().registerEvents(this, this);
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
