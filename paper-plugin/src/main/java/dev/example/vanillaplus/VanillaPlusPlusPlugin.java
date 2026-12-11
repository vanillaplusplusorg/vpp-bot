package dev.example.vanillaplus;

import com.google.gson.Gson;
import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.gson.JsonParseException;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import net.kyori.adventure.text.serializer.plain.PlainTextComponentSerializer;
import org.bukkit.Bukkit;
import org.bukkit.ChatColor;
import org.bukkit.OfflinePlayer;
import org.bukkit.command.CommandSender;
import org.bukkit.entity.Player;
import org.bukkit.plugin.java.JavaPlugin;

import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Base64;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.Callable;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.regex.Pattern;

public final class VanillaPlusPlusPlugin extends JavaPlugin {
    private static final Pattern NICKNAME_PATTERN = Pattern.compile("^[A-Za-z0-9_]{3,16}$");

    private final Gson gson = new Gson();
    private HttpServer server;
    private ExecutorService executor;
    private volatile String token;
    private TgImages tgImages;
    private ChatSync chatSync;

    @Override
    public void onEnable() {
        saveDefaultConfig();

        String host = getConfig().getString("host", "127.0.0.1");
        int port = getConfig().getInt("port", 8088);
        token = getConfig().getString("token", "");

        if (token == null || token.isBlank() || token.equals(Strings.DEFAULT_TOKEN.get())) {
            console("Set a strong token in " + Strings.CONFIG_PATH.get() + " before using the bridge.");
            Bukkit.getPluginManager().disablePlugin(this);
            return;
        }

        try {
            server = HttpServer.create(new InetSocketAddress(host, port), 0);
            server.createContext(Strings.WHITELIST_ADD_ENDPOINT.get(), this::handleWhitelistAdd);
            server.createContext(Strings.SERVER_STATUS_ENDPOINT.get(), this::handleServerStatus);
            server.createContext(Strings.SERVER_ONLINE_ENDPOINT.get(), this::handleServerOnline);
            server.createContext(Strings.PLAYER_INFO_ENDPOINT.get(), this::handlePlayerInfo);
            if (getConfig().getBoolean("console.enabled", false)) {
                server.createContext(Strings.CONSOLE_EXEC_ENDPOINT.get(), this::handleConsoleExec);
            }
            tgImages = new TgImages(this);
            tgImages.register();
            chatSync = new ChatSync(this, gson, tgImages);
            chatSync.register();
            server.createContext(Strings.CHAT_EVENTS_ENDPOINT.get(), this::handleChatEvents);
            server.createContext(Strings.CHAT_BROADCAST_ENDPOINT.get(), this::handleChatBroadcast);
            server.createContext(Strings.CHAT_IMAGE_ENDPOINT.get(), this::handleChatImage);
            server.createContext(Strings.CHAT_TPS_ENDPOINT.get(), this::handleChatTps);
            executor = Executors.newFixedThreadPool(4);
            server.setExecutor(executor);
            server.start();
            console(String.format(Strings.BRIDGE_LISTENING.get(), host, port));
        } catch (IOException exception) {
            console(String.format(Strings.BRIDGE_FAILED.get(), exception.getMessage()));
            Bukkit.getPluginManager().disablePlugin(this);
        }
    }

    private void handleConsoleExec(HttpExchange exchange) throws IOException {
        if (!exchange.getRequestMethod().equalsIgnoreCase("POST")) {
            sendJson(exchange, 405, Strings.ERROR_METHOD_NOT_ALLOWED.get());
            return;
        }

        if (!isAuthorized(exchange)) {
            sendJson(exchange, 401, Strings.ERROR_UNAUTHORIZED.get());
            return;
        }

        String command;
        try (InputStreamReader reader = new InputStreamReader(exchange.getRequestBody(), StandardCharsets.UTF_8)) {
            JsonObject body = gson.fromJson(reader, JsonObject.class);
            command = optionalString(body, "command");
        } catch (JsonParseException | IllegalStateException | UnsupportedOperationException exception) {
            sendJson(exchange, 400, Strings.ERROR_INVALID_JSON.get());
            return;
        }

        if (command == null || command.isBlank()) {
            sendJson(exchange, 422, Strings.ERROR_INVALID_COMMAND.get());
            return;
        }

        List<String> allowed = getConfig().getStringList("console.allowed-commands");
        boolean allowedToRun = false;
        if (allowed != null && !allowed.isEmpty()) {
            String lower = command.toLowerCase();
            for (String a : allowed) {
                String p = a == null ? "" : a.trim().toLowerCase();
                if (p.equals("*") || lower.equals(p) || lower.startsWith(p + " ")) {
                    allowedToRun = true;
                    break;
                }
            }
        }

        if (!allowedToRun) {
            sendJson(exchange, 403, Strings.ERROR_FORBIDDEN_COMMAND.get());
            return;
        }

        final ConsoleResult result;
        try {
            result = callOnServerThread(() -> dispatchConsole(command));
        } catch (Exception exception) {
            console("Console command failed: " + exception.getMessage());
            sendJson(exchange, 500, Strings.ERROR_SERVER_THREAD.get());
            return;
        }

        JsonObject response = new JsonObject();
        response.addProperty("status", "ok");
        response.addProperty("ok", result.ok());
        response.addProperty("command", command);
        response.addProperty("output", result.output());
        sendJson(exchange, 200, gson.toJson(response));
    }

    private record ConsoleResult(boolean ok, String output) {}

    private ConsoleResult dispatchConsole(String command) {
        List<String> lines = new ArrayList<>();
        CommandSender sender = Bukkit.createCommandSender(component -> {
            if (component == null) {
                return;
            }
            String plain = PlainTextComponentSerializer.plainText().serialize(component);
            plain = ChatColor.stripColor(plain);
            if (plain != null && !plain.isBlank()) {
                synchronized (lines) {
                    if (lines.size() < 100) {
                        lines.add(plain.trim());
                    }
                }
            }
        });
        boolean ok = Bukkit.dispatchCommand(sender, command);
        String output;
        synchronized (lines) {
            output = String.join("\n", lines);
        }
        if (output.length() > 3500) {
            output = output.substring(0, 3499) + "…";
        }
        console("Executed console command: " + command + " => " + (ok ? "ok" : "failed"));
        return new ConsoleResult(ok, output);
    }

    @Override
    public void onDisable() {
        if (chatSync != null && chatSync.enabled()) {
            chatSync.serverStopped(5000);
        }
        if (server != null) {
            server.stop(1);
        }
        if (executor != null) {
            executor.shutdownNow();
        }
        console(Strings.BRIDGE_STOPPED.get());
    }

    private void handleChatEvents(HttpExchange exchange) throws IOException {
        if (!exchange.getRequestMethod().equalsIgnoreCase("GET")) {
            sendJson(exchange, 405, Strings.ERROR_METHOD_NOT_ALLOWED.get());
            return;
        }
        if (!isAuthorized(exchange)) {
            sendJson(exchange, 401, Strings.ERROR_UNAUTHORIZED.get());
            return;
        }
        long after = 0;
        String rawAfter = getQueryParam(exchange, "after");
        if (rawAfter != null && !rawAfter.isBlank()) {
            try {
                after = Long.parseLong(rawAfter);
            } catch (NumberFormatException exception) {
                sendJson(exchange, 422, Strings.ERROR_INVALID_JSON.get());
                return;
            }
        }
        sendJson(exchange, 200, chatSync.poll(after));
    }

    private void handleChatBroadcast(HttpExchange exchange) throws IOException {
        if (!exchange.getRequestMethod().equalsIgnoreCase("POST")) {
            sendJson(exchange, 405, Strings.ERROR_METHOD_NOT_ALLOWED.get());
            return;
        }
        if (!isAuthorized(exchange)) {
            sendJson(exchange, 401, Strings.ERROR_UNAUTHORIZED.get());
            return;
        }
        String sender;
        String text;
        String reply;
        String format;
        String replyFormat;
        String stickerKey;
        List<ChatSync.EmojiSpan> emojis = new ArrayList<>();
        try (InputStreamReader reader = new InputStreamReader(exchange.getRequestBody(), StandardCharsets.UTF_8)) {
            JsonObject body = gson.fromJson(reader, JsonObject.class);
            sender = optionalString(body, "sender");
            text = optionalString(body, "text");
            reply = optionalString(body, "reply");
            format = optionalString(body, "format");
            replyFormat = optionalString(body, "reply_format");
            stickerKey = optionalString(body, "sticker_key");
            if (body != null && body.has("emojis") && body.get("emojis").isJsonArray()) {
                JsonArray arr = body.getAsJsonArray("emojis");
                for (JsonElement elem : arr) {
                    if (!elem.isJsonObject()) continue;
                    JsonObject obj = elem.getAsJsonObject();
                    if (!obj.has("offset") || !obj.has("length")) continue;
                    String key = optionalString(obj, "key");
                    if (!TgImages.isValidKey(key)) continue;
                    emojis.add(new ChatSync.EmojiSpan(
                            obj.get("offset").getAsInt(),
                            obj.get("length").getAsInt(),
                            key
                    ));
                }
            }
        } catch (JsonParseException | IllegalStateException | UnsupportedOperationException | NumberFormatException exception) {
            sendJson(exchange, 400, Strings.ERROR_INVALID_JSON.get());
            return;
        }
        if (sender.isBlank() || text.isBlank()) {
            sendJson(exchange, 422, Strings.ERROR_INVALID_JSON.get());
            return;
        }
        final String from = sender;
        final String message = text;
        final String quoted = reply;
        final String messageFormat = format;
        final String quoteFormat = replyFormat;
        final String sticker = stickerKey;
        final List<ChatSync.EmojiSpan> emojiSpans = List.copyOf(emojis);
        try {
            callOnServerThread(() -> {
                chatSync.broadcast(from, message, quoted, messageFormat, quoteFormat, emojiSpans, sticker);
                return true;
            });
        } catch (Exception exception) {
            console("Chat broadcast failed: " + exception.getMessage());
            sendJson(exchange, 500, Strings.ERROR_SERVER_THREAD.get());
            return;
        }
        sendJson(exchange, 200, Strings.STATUS_OK.get());
    }

    private void handleChatImage(HttpExchange exchange) throws IOException {
        if (!exchange.getRequestMethod().equalsIgnoreCase("POST")) {
            sendJson(exchange, 405, Strings.ERROR_METHOD_NOT_ALLOWED.get());
            return;
        }
        if (!isAuthorized(exchange)) {
            sendJson(exchange, 401, Strings.ERROR_UNAUTHORIZED.get());
            return;
        }
        String key;
        String pngBase64;
        try (InputStreamReader reader = new InputStreamReader(exchange.getRequestBody(), StandardCharsets.UTF_8)) {
            JsonObject body = gson.fromJson(reader, JsonObject.class);
            key = optionalString(body, "key");
            pngBase64 = optionalString(body, "png");
        } catch (JsonParseException | IllegalStateException | UnsupportedOperationException exception) {
            sendJson(exchange, 400, Strings.ERROR_INVALID_JSON.get());
            return;
        }
        if (!TgImages.isValidKey(key) || pngBase64.isBlank()) {
            sendJson(exchange, 422, Strings.ERROR_INVALID_JSON.get());
            return;
        }
        byte[] png;
        try {
            png = Base64.getDecoder().decode(pngBase64);
        } catch (IllegalArgumentException exception) {
            sendJson(exchange, 422, Strings.ERROR_INVALID_JSON.get());
            return;
        }
        if (tgImages == null || !tgImages.save(key, png)) {
            sendJson(exchange, 422, Strings.ERROR_INVALID_JSON.get());
            return;
        }
        sendJson(exchange, 200, Strings.STATUS_OK.get());
    }

    private static String optionalString(JsonObject body, String key) {
        if (body == null || !body.has(key) || body.get(key).isJsonNull()) {
            return "";
        }
        return body.get(key).getAsString();
    }

    private void handleChatTps(HttpExchange exchange) throws IOException {
        if (!exchange.getRequestMethod().equalsIgnoreCase("GET")) {
            sendJson(exchange, 405, Strings.ERROR_METHOD_NOT_ALLOWED.get());
            return;
        }
        if (!isAuthorized(exchange)) {
            sendJson(exchange, 401, Strings.ERROR_UNAUTHORIZED.get());
            return;
        }
        final String body;
        try {
            body = callOnServerThread(chatSync::tps);
        } catch (Exception exception) {
            console("TPS query failed: " + exception.getMessage());
            sendJson(exchange, 500, Strings.ERROR_SERVER_THREAD.get());
            return;
        }
        sendJson(exchange, 200, body);
    }

    private void handleWhitelistAdd(HttpExchange exchange) throws IOException {
        if (!exchange.getRequestMethod().equalsIgnoreCase("POST")) {
            sendJson(exchange, 405, Strings.ERROR_METHOD_NOT_ALLOWED.get());
            return;
        }

        if (!isAuthorized(exchange)) {
            sendJson(exchange, 401, Strings.ERROR_UNAUTHORIZED.get());
            return;
        }

        String nickname;
        try (InputStreamReader reader = new InputStreamReader(exchange.getRequestBody(), StandardCharsets.UTF_8)) {
            JsonObject body = gson.fromJson(reader, JsonObject.class);
            nickname = optionalString(body, "nickname");
        } catch (JsonParseException | IllegalStateException | UnsupportedOperationException exception) {
            sendJson(exchange, 400, Strings.ERROR_INVALID_JSON.get());
            return;
        }

        if (!NICKNAME_PATTERN.matcher(nickname).matches()) {
            sendJson(exchange, 422, Strings.ERROR_INVALID_NICKNAME.get());
            return;
        }

        final boolean added;
        try {
            added = callOnServerThread(() -> whitelistPlayer(nickname));
        } catch (Exception exception) {
            console("Whitelist add failed for " + nickname + ": " + exception.getMessage());
            sendJson(exchange, 500, Strings.ERROR_SERVER_THREAD.get());
            return;
        }
        if (!added) {
            sendJson(exchange, 404, Strings.ERROR_UNKNOWN_PLAYER.get());
            return;
        }

        sendJson(exchange, 200, Strings.STATUS_OK.get());
    }

    private boolean whitelistPlayer(String nickname) {
        UUID uniqueId = Bukkit.getPlayerUniqueId(nickname);
        if (uniqueId == null) {
            return false;
        }
        OfflinePlayer player = Bukkit.getOfflinePlayer(uniqueId);
        player.setWhitelisted(true);
        console("Whitelisted player " + nickname);
        return true;
    }

    private void handleServerStatus(HttpExchange exchange) throws IOException {
        if (!exchange.getRequestMethod().equalsIgnoreCase("GET")) {
            sendJson(exchange, 405, Strings.ERROR_METHOD_NOT_ALLOWED.get());
            return;
        }

        if (!isAuthorized(exchange)) {
            sendJson(exchange, 401, Strings.ERROR_UNAUTHORIZED.get());
            return;
        }

        final String body;
        try {
            body = callOnServerThread(this::buildServerStatusJson);
        } catch (Exception exception) {
            console("Server status failed: " + exception.getMessage());
            sendJson(exchange, 500, Strings.ERROR_SERVER_THREAD.get());
            return;
        }
        sendJson(exchange, 200, body);
    }

    private String buildServerStatusJson() {
        JsonObject response = new JsonObject();
        response.addProperty("status", "ok");
        response.addProperty("name", Bukkit.getName());
        response.addProperty("version", Bukkit.getVersion());
        response.addProperty("minecraft_version", Bukkit.getMinecraftVersion());
        response.addProperty("bukkit_version", Bukkit.getBukkitVersion());
        response.addProperty("online", Bukkit.getOnlinePlayers().size());
        response.addProperty("max_players", Bukkit.getMaxPlayers());
        response.addProperty("whitelist", Bukkit.hasWhitelist());
        response.addProperty("console_enabled", getConfig().getBoolean("console.enabled", false));
        return gson.toJson(response);
    }

    private void handleServerOnline(HttpExchange exchange) throws IOException {
        if (!exchange.getRequestMethod().equalsIgnoreCase("GET")) {
            sendJson(exchange, 405, Strings.ERROR_METHOD_NOT_ALLOWED.get());
            return;
        }

        if (!isAuthorized(exchange)) {
            sendJson(exchange, 401, Strings.ERROR_UNAUTHORIZED.get());
            return;
        }

        final String body;
        try {
            body = callOnServerThread(this::buildOnlineJson);
        } catch (Exception exception) {
            console("Online list failed: " + exception.getMessage());
            sendJson(exchange, 500, Strings.ERROR_SERVER_THREAD.get());
            return;
        }
        sendJson(exchange, 200, body);
    }

    private String buildOnlineJson() {
        List<String> players = new ArrayList<>();
        for (Player player : Bukkit.getOnlinePlayers()) {
            players.add(player.getName());
        }
        JsonObject response = new JsonObject();
        response.addProperty("status", "ok");
        response.addProperty("online", players.size());
        response.addProperty("max_players", Bukkit.getMaxPlayers());
        response.add("players", gson.toJsonTree(players));
        return gson.toJson(response);
    }

    private void handlePlayerInfo(HttpExchange exchange) throws IOException {
        if (!exchange.getRequestMethod().equalsIgnoreCase("GET")) {
            sendJson(exchange, 405, Strings.ERROR_METHOD_NOT_ALLOWED.get());
            return;
        }

        if (!isAuthorized(exchange)) {
            sendJson(exchange, 401, Strings.ERROR_UNAUTHORIZED.get());
            return;
        }

        String nickname = getQueryParam(exchange, "name");
        if (nickname == null || !NICKNAME_PATTERN.matcher(nickname).matches()) {
            sendJson(exchange, 422, Strings.ERROR_INVALID_NICKNAME.get());
            return;
        }

        final String body;
        try {
            body = callOnServerThread(() -> buildPlayerInfoJson(nickname));
        } catch (Exception exception) {
            console("Player info failed for " + nickname + ": " + exception.getMessage());
            sendJson(exchange, 500, Strings.ERROR_SERVER_THREAD.get());
            return;
        }
        sendJson(exchange, 200, body);
    }

    private String buildPlayerInfoJson(String nickname) {
        Player player = Bukkit.getPlayerExact(nickname);
        JsonObject response = new JsonObject();
        response.addProperty("status", "ok");
        response.addProperty("name", nickname);
        response.addProperty("online", player != null);
        if (player != null && player.getAddress() != null) {
            InetSocketAddress address = player.getAddress();
            response.addProperty("ip", address.getAddress().getHostAddress());
            response.addProperty("port", address.getPort());
        }
        return gson.toJson(response);
    }

    private <T> T callOnServerThread(Callable<T> task) throws Exception {
        if (Bukkit.isPrimaryThread()) {
            return task.call();
        }

        CompletableFuture<T> future = new CompletableFuture<>();
        Bukkit.getScheduler().runTask(this, () -> {
            try {
                future.complete(task.call());
            } catch (Throwable throwable) {
                future.completeExceptionally(throwable);
            }
        });
        try {
            return future.get(4, TimeUnit.SECONDS);
        } catch (TimeoutException exception) {
            throw new IOException("Timed out waiting for the server thread", exception);
        } catch (InterruptedException exception) {
            Thread.currentThread().interrupt();
            throw new IOException("Interrupted while waiting for the server thread", exception);
        } catch (ExecutionException exception) {
            Throwable cause = exception.getCause() == null ? exception : exception.getCause();
            if (cause instanceof Exception checked) {
                throw checked;
            }
            throw new IOException(cause);
        }
    }

    private String getQueryParam(HttpExchange exchange, String name) {
        String query = exchange.getRequestURI().getRawQuery();
        if (query == null || query.isBlank()) {
            return null;
        }
        for (String part : query.split("&")) {
            String[] pair = part.split("=", 2);
            try {
                String key = URLDecoder.decode(pair[0], StandardCharsets.UTF_8);
                if (key.equals(name)) {
                    return pair.length > 1 ? URLDecoder.decode(pair[1], StandardCharsets.UTF_8) : "";
                }
            } catch (IllegalArgumentException exception) {
                return null;
            }
        }
        return null;
    }

    public void reloadBridgeConfig() {
        reloadConfig();
        token = getConfig().getString("token", "");
    }

    private boolean isAuthorized(HttpExchange exchange) {
        String current = token;
        if (current == null || current.isBlank() || current.equals(Strings.DEFAULT_TOKEN.get())) {
            return false;
        }
        String authorization = exchange.getRequestHeaders().getFirst("Authorization");
        if (authorization == null) {
            return false;
        }
        return MessageDigest.isEqual(
                ("Bearer " + current).getBytes(StandardCharsets.UTF_8),
                authorization.getBytes(StandardCharsets.UTF_8)
        );
    }

    private void sendJson(HttpExchange exchange, int status, String body) throws IOException {
        byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
        exchange.getResponseHeaders().set("Content-Type", "application/json; charset=utf-8");
        exchange.sendResponseHeaders(status, bytes.length);
        try (OutputStream output = exchange.getResponseBody()) {
            output.write(bytes);
        }
    }

    private void console(String message) {
        getLogger().info(message);
    }
}
