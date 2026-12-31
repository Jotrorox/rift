import java.nio.file.Files;
import java.nio.file.Path;
import net.minecraft.client.Minecraft;
import net.minecraft.core.BlockPos;
import net.minecraft.world.entity.EntityTypes;
import net.minecraft.world.item.Items;
import net.minecraft.world.level.block.Blocks;

/** Read the vanilla client's state on its own thread, without changing any game classes. */
public final class GameplayProbe {
    private static String last = "";

    public static void premain(String ignored) {
        Thread.ofPlatform().daemon().start(() -> {
            try {
                // Don't initialize game classes before the launcher does.
                while (!Files.exists(Path.of("joined"))) Thread.sleep(100);
                var game = Minecraft.getInstance();
                while (true) {
                    game.submit(() -> sample(game)).join();
                    Thread.sleep(200);
                }
            } catch (InterruptedException stopped) {
                Thread.currentThread().interrupt();
            }
        });
    }

    private static void sample(Minecraft game) {
        var world = game.level;
        var player = game.player;
        if (world == null || player == null) return;
        var block = world.getBlockState(new BlockPos(8, 64, 8)).getBlock();
        boolean lobby = block == Blocks.GOLD_BLOCK;
        if (!lobby && block != Blocks.DIAMOND_BLOCK) return;
        var inventory = player.getInventory();
        boolean item = false;
        for (int i = 0; i < inventory.getContainerSize(); i++) {
            item |= inventory.getItem(i).getItem() == (lobby ? Items.DIAMOND_SWORD : Items.IRON_AXE);
        }
        boolean mob = false;
        for (var entity : world.entitiesForRendering()) {
            mob |= entity.getType() == (lobby ? EntityTypes.PIG : EntityTypes.COW);
        }
        var screen = game.gui.screen();
        var menu = player.containerMenu;
        boolean open = screen != null && screen.getTitle().getString().equals("Rift shop")
                && menu != player.inventoryMenu && menu.getSlot(0).getItem().getItem() == Items.EMERALD;
        String state = (lobby ? "lobby" : "arena") + " item=" + item + " mob=" + mob + " menu=" + open
                + " chunks=" + world.getChunkSource().getLoadedChunksCount();
        if (!last.equals(state)) {
            System.out.println("[rift-gameplay] " + state);
            last = state;
        }
    }
}
