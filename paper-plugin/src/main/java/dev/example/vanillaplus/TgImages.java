package dev.example.vanillaplus;

import org.bukkit.Bukkit;
import org.bukkit.entity.Player;
import org.bukkit.event.EventHandler;
import org.bukkit.event.Listener;
import org.bukkit.event.player.PlayerQuitEvent;
import org.bukkit.plugin.messaging.PluginMessageListener;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.util.ArrayDeque;
import java.util.Arrays;
import java.util.HashMap;
import java.util.HexFormat;
import java.util.Map;
import java.util.UUID;

/**
 * Serves Telegram premium emoji and sticker PNGs to V++ Client over plugin channel "vpp:tg_image".
 * Wire format matches VppClient's TgImages:
 *   client -> server: 'G' + up to 32 keys of 12 bytes
 *   server -> client: 'I' + 12-byte key + PNG bytes
 */
public final class TgImages implements PluginMessageListener, Listener {
    public static final String CHANNEL = "vpp:tg_image";
    public static final String FONT = "vpptg";
    public static final int ROWS = 4;
    private static final int KEY_BYTES = 12;
    private static final int MAX_ASK = 32;
    private static final int ASK_LIMIT = 256;
    public static final int MAX_PNG_BYTES = 256 * 1024;
    private static final byte[] PNG_MAGIC = {(byte) 0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A};

    private final VanillaPlusPlusPlugin plugin;
    private final Path folder;
    private final Map<UUID, ArrayDeque<Long>> asks = new HashMap<>();

    public TgImages(VanillaPlusPlusPlugin plugin) {
        this.plugin = plugin;
        this.folder = plugin.getDataFolder().toPath().resolve("tg-images");
        try {
            Files.createDirectories(folder);
        } catch (IOException exception) {
            plugin.getLogger().warning("Could not create tg-images directory: " + exception.getMessage());
        }
    }

    public void register() {
        Bukkit.getMessenger().registerOutgoingPluginChannel(plugin, CHANNEL);
        Bukkit.getMessenger().registerIncomingPluginChannel(plugin, CHANNEL, this);
        Bukkit.getPluginManager().registerEvents(this, plugin);
    }

    public static boolean draws(Player player) {
        return player.getListeningPluginChannels().contains(CHANNEL);
    }

    public static boolean isValidKey(String key) {
        if (key == null || key.length() != KEY_BYTES * 2) {
            return false;
        }
        for (int i = 0; i < key.length(); i++) {
            char c = key.charAt(i);
            if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) {
                return false;
            }
        }
        return true;
    }

    public boolean ready(String key) {
        return isValidKey(key) && Files.exists(file(key));
    }

    public boolean save(String key, byte[] png) throws IOException {
        if (!isValidKey(key) || png == null || png.length < PNG_MAGIC.length || png.length > MAX_PNG_BYTES) {
            return false;
        }
        for (int i = 0; i < PNG_MAGIC.length; i++) {
            if (png[i] != PNG_MAGIC[i]) {
                return false;
            }
        }
        Files.createDirectories(folder);
        Path target = file(key);
        Path tmp = folder.resolve(key + ".png.tmp");
        Files.write(tmp, png);
        Files.move(tmp, target, StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE);
        return true;
    }

    private Path file(String key) {
        return folder.resolve(key + ".png");
    }

    @Override
    public void onPluginMessageReceived(String channel, Player player, byte[] message) {
        if (!CHANNEL.equals(channel) || message.length < 1 + KEY_BYTES || message[0] != 'G') {
            return;
        }
        int payloadLen = message.length - 1;
        if (payloadLen % KEY_BYTES != 0) {
            return;
        }
        int count = payloadLen / KEY_BYTES;
        if (count > MAX_ASK) {
            return;
        }
        long now = System.currentTimeMillis();
        synchronized (asks) {
            ArrayDeque<Long> times = asks.computeIfAbsent(player.getUniqueId(), id -> new ArrayDeque<>());
            while (!times.isEmpty() && now - times.peekFirst() > 10_000L) {
                times.pollFirst();
            }
            if (times.size() + count > ASK_LIMIT) {
                return;
            }
            for (int i = 0; i < count; i++) {
                times.addLast(now);
            }
        }
        Bukkit.getScheduler().runTaskAsynchronously(plugin, () -> {
            for (int i = 0; i < count; i++) {
                byte[] rawKey = Arrays.copyOfRange(message, 1 + i * KEY_BYTES, 1 + (i + 1) * KEY_BYTES);
                String hex = HexFormat.of().formatHex(rawKey);
                Path f = file(hex);
                if (!Files.exists(f)) {
                    continue;
                }
                try {
                    byte[] png = Files.readAllBytes(f);
                    if (png.length > MAX_PNG_BYTES) {
                        continue;
                    }
                    byte[] out = new byte[1 + KEY_BYTES + png.length];
                    out[0] = 'I';
                    System.arraycopy(rawKey, 0, out, 1, KEY_BYTES);
                    System.arraycopy(png, 0, out, 1 + KEY_BYTES, png.length);
                    Bukkit.getScheduler().runTask(plugin, () -> {
                        if (player.isOnline()) {
                            player.sendPluginMessage(plugin, CHANNEL, out);
                        }
                    });
                } catch (IOException ignored) {
                    // skip unreadable file
                }
            }
        });
    }

    @EventHandler
    public void onQuit(PlayerQuitEvent event) {
        synchronized (asks) {
            asks.remove(event.getPlayer().getUniqueId());
        }
    }
}
