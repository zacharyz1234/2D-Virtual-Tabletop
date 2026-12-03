package virtualTabletop.database;

import com.google.gson.*;
import virtualTabletop.TabletopState;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.nio.file.Files;
import java.util.*;

/** Loopback-only adapter between the Python game host and Java/JDBC. */
public final class DatabaseServer {
    private static final Gson JSON = new GsonBuilder().serializeNulls().create();
    private final Path directory;
    private final Path assets;
    private final Map<String, Room> rooms = new HashMap<>();
    private final Map<String, TabletopState> tables = new HashMap<>();
    private record Room(TabletopDatabase db, long deckId, List<TabletopDatabase.Hand> hands) { }

    private DatabaseServer(Path directory, Path assets) { this.directory = directory; this.assets = assets; }

    public static void main(String[] args) throws Exception {
        if (args.length > 3) throw new IllegalArgumentException("Usage: DatabaseServer [port] [database-directory] [asset-root]");
        int port = args.length > 0 ? Integer.parseInt(args[0]) : 8081;
        var adapter = new DatabaseServer(Path.of(args.length > 1 ? args[1] : "data/rooms"),
                Path.of(args.length > 2 ? args[2] : "."));
        var server = HttpServer.create(new InetSocketAddress("127.0.0.1", port), 0);
        server.createContext("/", adapter::handle);
        Runtime.getRuntime().addShutdownHook(new Thread(() -> {
            server.stop(0);
            synchronized (adapter) {
                adapter.rooms.values().forEach(room -> { try { room.db().close(); } catch (Exception ignored) { } });
            }
        }));
        server.start();
        System.out.println("Java database service: http://127.0.0.1:" + server.getAddress().getPort());
        System.out.println("Room databases: " + adapter.directory.toAbsolutePath().normalize());
    }

    private synchronized void handle(HttpExchange exchange) throws IOException {
        try {
            if (exchange.getRequestURI().getPath().equals("/health") && exchange.getRequestMethod().equals("GET")) {
                reply(exchange, 200, Map.of("service", "tabletop-java-database", "version", 2));
                return;
            }
            if (!exchange.getRequestURI().getPath().equals("/room") || !exchange.getRequestMethod().equals("POST")) {
                reply(exchange, 404, Map.of("error", "Unknown database endpoint")); return;
            }
            // No browser CORS API: only the local Python host should call this service.
            if (exchange.getRequestHeaders().getFirst("Origin") != null) {
                reply(exchange, 403, Map.of("error", "Use the Python host")); return;
            }
            byte[] bytes = exchange.getRequestBody().readNBytes(8 * 1024 * 1024 + 1);
            if (bytes.length > 8 * 1024 * 1024) throw new IllegalArgumentException("Database request too large");
            JsonObject request = JsonParser.parseString(new String(bytes, StandardCharsets.UTF_8)).getAsJsonObject();
            String session = text(request, "session");
            String name = text(request, "room");
            if (!session.matches("[a-f0-9]{32}") || !name.matches("[A-Za-z0-9_-]{1,40}")) {
                throw new IllegalArgumentException("Invalid room identity");
            }
            String action = text(request, "action");
            if (!Set.of("open", "save", "createCard", "importDeck", "table").contains(action)) throw new IllegalArgumentException("Unknown database action");
            String key = session + "/" + name;
            // Hex avoids Windows reserved filenames and case-insensitive room-name collisions.
            String fileName = HexFormat.of().formatHex(name.getBytes(StandardCharsets.UTF_8)) + ".db";
            Room room = rooms.get(key);
            if (room == null) {
                if (!action.equals("open") && !action.equals("table") && !Files.isRegularFile(directory.resolve(session).resolve(fileName))) {
                    throw new IllegalArgumentException("Open the room before saving it");
                }
                if (rooms.size() >= 100) throw new IllegalArgumentException("Database room limit reached; restart both services");
                var db = TabletopDatabase.open(directory.resolve(session).resolve(fileName));
                try {
                    var standard = db.seedStandardCards(assets);
                    if (db.listDeckIds().isEmpty()) {
                        var setup = db.createTable(standard.stream().map(TabletopDatabase.CardDefinition::cardId).toList(),
                                List.of("player1", "player2", "player3", "player4"), true);
                        room = new Room(db, setup.deckId(), setup.hands());
                    } else {
                        var hands = db.listHands();
                        if (hands.size() != 4) throw new IllegalArgumentException("Invalid room database layout");
                        room = new Room(db, db.listDeckIds().get(0), hands);
                    }
                    rooms.put(key, room);
                } catch (Exception failure) { db.close(); throw failure; }
            }
            // The browser sandbox uses its own state manager. Original database
            // operations below remain available to callers that do not use live tables.
            if (action.equals("table")) {
                TabletopState table = tables.get(key);
                if (table == null) {
                    table = new TabletopState(room.db(), room.hands(), assets, session);
                    tables.put(key, table);
                }
                reply(exchange, 200, table.request(request));
                return;
            }
            if (tables.containsKey(key) && !action.equals("open")) {
                throw new IllegalArgumentException("Use the tabletop API to change an active table");
            }
            if (action.equals("importDeck")) {
                List<TabletopDatabase.DeckEntry> entries = new ArrayList<>();
                for (JsonElement element : request.getAsJsonArray("cards")) {
                    JsonObject entry = element.getAsJsonObject();
                    String imagePath = text(entry, "imagePath");
                    TabletopDatabase.assetUrl(imagePath);
                    if (!imagePath.startsWith("images/custom/" + session + "/") || !Files.isRegularFile(assets.resolve(imagePath))) {
                        throw new IllegalArgumentException("Missing imported card image");
                    }
                    entries.add(new TabletopDatabase.DeckEntry(text(entry, "name"), imagePath,
                            entry.get("quantity").getAsBigDecimal().intValueExact()));
                }
                long target = request.has("deckId") ? request.get("deckId").getAsLong() : room.deckId();
                long imported = room.db().importCustomDeck(target, entries, request.get("replace").getAsBoolean());
                reply(exchange, 200, Map.of("snapshot", room.db().getTableSnapshot(), "hands", room.hands(), "importedDeckId", imported));
            } else if (action.equals("createCard")) {
                String cardName = text(request, "name").trim();
                String imagePath = text(request, "imagePath");
                if (cardName.isEmpty() || cardName.codePointCount(0, cardName.length()) > 100) throw new IllegalArgumentException("Card name must be 1–100 characters");
                TabletopDatabase.assetUrl(imagePath);
                if (!imagePath.startsWith("images/custom/" + session + "/") || !Files.isRegularFile(assets.resolve(imagePath))) {
                    throw new IllegalArgumentException("Upload the custom image to the host before registering it");
                }
                reply(exchange, 200, Map.of("card", room.db().createCustomCard(cardName, imagePath)));
            } else if (action.equals("save")) {
                Map<Long, List<Long>> hands = new LinkedHashMap<>();
                JsonArray orders = request.getAsJsonArray("hands");
                if (orders.size() != 4) throw new IllegalArgumentException("Expected four hands");
                for (int i = 0; i < 4; i++) hands.put(room.hands().get(i).handId(), ids(orders.get(i).getAsJsonArray()));
                Map<Long, List<Long>> decks = new LinkedHashMap<>();
                if (request.has("decks")) {
                    for (JsonElement element : request.getAsJsonArray("decks")) {
                        JsonObject deck = element.getAsJsonObject();
                        long id = deck.get("deckId").getAsBigDecimal().longValueExact();
                        if (decks.put(id, ids(deck.getAsJsonArray("cards"))) != null) throw new IllegalArgumentException("Duplicate deck");
                    }
                } else decks.put(room.deckId(), ids(request.getAsJsonArray("deck")));
                room.db().saveTableLayout(decks, hands, ids(request.getAsJsonArray("table")));
                reply(exchange, 200, Map.of("saved", true));
            } else {
                reply(exchange, 200, Map.of("deckId", room.deckId(), "hands", room.hands(),
                        "snapshot", room.db().getTableSnapshot()));
            }
        } catch (TabletopState.RequestError failure) {
            reply(exchange, failure.status, Map.of("error", failure.getMessage()));
        } catch (IllegalArgumentException | IllegalStateException | NullPointerException | JsonParseException | ArithmeticException failure) {
            reply(exchange, 400, Map.of("error", "Invalid database request: " + failure.getMessage()));
        } catch (Exception failure) {
            System.err.println("Database request failed: " + failure.getMessage());
            reply(exchange, 503, Map.of("error", "Java database operation failed; check the Java service terminal"));
        } finally { exchange.close(); }
    }

    private static String text(JsonObject object, String key) { return object.get(key).getAsString(); }
    private static List<Long> ids(JsonArray array) {
        List<Long> result = new ArrayList<>();
        for (JsonElement item : array) result.add(item.getAsBigDecimal().longValueExact());
        return result;
    }
    private static void reply(HttpExchange exchange, int status, Object body) throws IOException {
        byte[] payload = JSON.toJson(body).getBytes(StandardCharsets.UTF_8);
        exchange.getResponseHeaders().set("Content-Type", "application/json; charset=utf-8");
        exchange.getResponseHeaders().set("Cache-Control", "no-store");
        exchange.sendResponseHeaders(status, payload.length);
        exchange.getResponseBody().write(payload);
    }
}
