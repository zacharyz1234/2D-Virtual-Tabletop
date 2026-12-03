package virtualTabletop;

import com.google.gson.*;
import virtualTabletop.database.TabletopDatabase;
import java.nio.file.*;
import java.util.*;
import java.util.concurrent.ThreadLocalRandom;

/** A shared tabletop sandbox. No turns, scoring, or game-specific rules. */
public final class TabletopState {
    private static final Gson JSON = new GsonBuilder().serializeNulls().create();

    // SQLite stores card definitions and locations. This object owns the live room state.
    private final TabletopDatabase db;
    private final List<TabletopDatabase.Hand> hands;
    private final Path assets;
    private final String session;

    // Uses the same field names as the browser snapshots; Java remains authoritative.
    private JsonObject state;

    // seen uses monotonic nanoseconds so clock changes do not expire seats incorrectly.
    private record Player(int seat, long seen) {}

    private final Map<String, Player> players = new HashMap<>();

    // Request IDs make retried POSTs safe without applying a draw/flip twice.
    private final LinkedHashMap<String, JsonObject> completed = new LinkedHashMap<>();

    // Track completed ZIP imports separately so repeated uploads do not duplicate decks.
    private final Map<String, JsonObject> imports = new HashMap<>();

    /** Carries an HTTP status back through Python, such as 401 or a full-room 409. */
    public static final class RequestError extends RuntimeException {
        public final int status;

        public RequestError(int status, String message) {
            super(message);
            this.status = status;
        }
    }

    /** Load the persisted cards and initialize one independent tabletop room. */
    public TabletopState(
            TabletopDatabase db, List<TabletopDatabase.Hand> hands, Path assets, String session)
            throws Exception {
        this.db = db;
        this.hands = hands;
        this.assets = assets;
        this.session = session;
        state =
                obj(
                        "decks",
                        new JsonArray(),
                        "tableCards",
                        new JsonArray(),
                        "tokens",
                        new JsonArray(),
                        "dice",
                        new JsonArray(),
                        "topZIndex",
                        10,
                        "revision",
                        0,
                        "serverId",
                        id());
        refresh();
        // Seats are ephemeral: a new Java process must not give recovered private
        // hands to unrelated players who happen to claim the same seat number.
        for (JsonObject c : objects(array("tableCards"))) {
            c.add("hand", JsonNull.INSTANCE);
            c.addProperty("faceDown", true);
        }
        save();
    }

    // Browser-visible IDs are random; they must not reveal a hidden card's identity.
    private static String id() {
        return UUID.randomUUID().toString().replace("-", "");
    }

    // Build a JSON object from alternating field names and values.
    private static JsonObject obj(Object... pairs) {
        JsonObject result = new JsonObject();
        for (int i = 0; i < pairs.length; i += 2)
            result.add((String) pairs[i], JSON.toJsonTree(pairs[i + 1]));
        return result;
    }

    // Optional text fields use an empty string when absent or explicitly null.
    private static String str(JsonObject o, String k) {
        return o.has(k) && !o.get(k).isJsonNull() ? o.get(k).getAsString() : "";
    }

    // Reject fractional values instead of silently rounding seat or die numbers.
    private static int integer(JsonObject o, String k) {
        if (!o.has(k) || !o.get(k).isJsonPrimitive() || !o.getAsJsonPrimitive(k).isNumber())
            throw new IllegalArgumentException("Invalid " + k);
        return o.get(k).getAsBigDecimal().intValueExact();
    }

    // Internally, zero means the shared table; the JSON representation uses null.
    private static int hand(JsonObject o) {
        return o.has("hand") && !o.get("hand").isJsonNull() ? integer(o, "hand") : 0;
    }

    // Validate coordinates and clamp them to the accepted numeric range.
    private static double number(JsonObject o, String k, double fallback) {
        if (!o.has(k)) return fallback;
        if (!o.get(k).isJsonPrimitive() || !o.getAsJsonPrimitive(k).isNumber())
            throw new IllegalArgumentException("Invalid " + k);
        double n = o.get(k).getAsDouble();
        if (!Double.isFinite(n)) throw new IllegalArgumentException("Invalid " + k);
        return Math.max(0, Math.min(4000, n));
    }

    private JsonArray array(String key) {
        return state.getAsJsonArray(key);
    }

    // Copy the list of references so callers can safely remove entries while iterating.
    private static List<JsonObject> objects(JsonArray a) {
        List<JsonObject> r = new ArrayList<>();
        for (JsonElement e : a) r.add(e.getAsJsonObject());
        return r;
    }

    // A revision lets browsers ignore older responses that arrive out of order.
    private void bump() {
        state.addProperty("revision", state.get("revision").getAsLong() + 1);
    }

    // Higher zIndex values draw a piece above the other pieces.
    private void raise(JsonObject item) {
        int z = integer(state, "topZIndex") + 1;
        state.addProperty("topZIndex", z);
        item.addProperty("zIndex", z);
    }

    /** Find a pile and optionally enforce who may manage it. P1 manages the shared pile. */
    private JsonObject deck(String identity, int seat, boolean manage) {
        JsonObject d =
                objects(array("decks")).stream()
                        .filter(v -> identity.isEmpty() || str(v, "id").equals(identity))
                        .findFirst()
                        .orElseThrow(
                                () -> new IllegalArgumentException("This deck no longer exists"));
        int owner = d.get("owner").isJsonNull() ? 0 : integer(d, "owner");
        if (manage && owner != seat && !(owner == 0 && seat == 1))
            throw new IllegalArgumentException(
                    "Select your own deck (only P1 manages the shared deck)");
        return d;
    }

    // Remember the original pile when a card is returned, regardless of the selected deck.
    private JsonObject home(JsonObject card) {
        try {
            return deck(str(card, "_homeDeck"), 0, false);
        } catch (IllegalArgumentException e) {
            return deck("", 0, false);
        }
    }

    // Collect both cards in piles and cards currently in play.
    private List<JsonObject> cards() {
        List<JsonObject> result = new ArrayList<>(objects(array("tableCards")));
        for (JsonObject d : objects(array("decks")))
            result.addAll(objects(d.getAsJsonArray("cards")));
        return result;
    }

    // Replace only the pile order; each card keeps its identity and metadata.
    private static void shuffle(JsonObject d) {
        List<JsonObject> items = objects(d.getAsJsonArray("cards"));
        Collections.shuffle(items);
        JsonArray a = new JsonArray();
        items.forEach(a::add);
        d.add("cards", a);
    }

    /** Save deck order, hands, and shared cards together through one database transaction. */
    private void save() throws Exception {
        Map<Long, List<Long>> decks = new LinkedHashMap<>(), handOrders = new LinkedHashMap<>();
        for (JsonObject d : objects(array("decks"))) {
            List<Long> ids = new ArrayList<>();
            for (JsonObject c : objects(d.getAsJsonArray("cards")))
                ids.add(c.get("_instanceId").getAsLong());
            // SQLite stores the next draw first; the live pile stores it last.
            Collections.reverse(ids);
            decks.put(d.get("_deckId").getAsLong(), ids);
        }
        List<Long> table = new ArrayList<>();
        for (int i = 1; i <= 4; i++) handOrders.put(hands.get(i - 1).handId(), new ArrayList<>());
        for (JsonObject c : objects(array("tableCards"))) {
            long identity = c.get("_instanceId").getAsLong();
            if (hand(c) == 0) table.add(identity);
            else handOrders.get(hands.get(hand(c) - 1).handId()).add(identity);
        }
        db.saveTableLayout(decks, handOrders, table);
    }

    // Convert a database card copy into the fields needed for rendering.
    private JsonObject card(TabletopDatabase.CardView record) {
        JsonObject c =
                obj(
                        "id",
                        id(),
                        "_instanceId",
                        record.instanceId(),
                        "name",
                        record.name(),
                        "imageUrl",
                        record.imageUrl(),
                        "face",
                        null,
                        "suit",
                        null,
                        "x",
                        550,
                        "y",
                        300,
                        "rotation",
                        0,
                        "faceDown",
                        true,
                        "hand",
                        null,
                        "zIndex",
                        10);
        String file =
                Path.of(record.imagePath()).getFileName().toString().replaceFirst("\\.[^.]+$", "");
        String[] parts = file.split("_of_");
        // Standard artwork filenames encode suit/rank. Custom artwork keeps those fields null.
        if (parts.length == 2)
            try {
                Suit suit = Suit.valueOf(parts[1].toUpperCase(Locale.ROOT));
                CardFace face =
                        parts[0].matches("[0-9]+")
                                ? CardFace.values()[Integer.parseInt(parts[0]) - 1]
                                : CardFace.valueOf(parts[0].toUpperCase(Locale.ROOT));
                c.addProperty("suit", suit.name());
                c.add(
                        "face",
                        obj(
                                "name",
                                face.name(),
                                "value",
                                face.getCardValue(),
                                "isFace",
                                face.isFace(),
                                "file",
                                parts[0]));
            } catch (IllegalArgumentException | IndexOutOfBoundsException ignored) {
            }
        return c;
    }

    /** Merge a database snapshot with existing visual state after loading or importing cards. */
    private void refresh() throws Exception {
        var snapshot = db.getTableSnapshot();
        Map<Long, JsonObject> existing = new HashMap<>(), decks = new LinkedHashMap<>();
        for (JsonObject c : cards()) existing.put(c.get("_instanceId").getAsLong(), c);
        Map<Long, JsonObject> previous = new HashMap<>();
        for (JsonObject d : objects(array("decks"))) previous.put(d.get("_deckId").getAsLong(), d);
        for (long identity : snapshot.deckIds()) {
            int index = decks.size();
            JsonObject d = previous.get(identity);
            if (d == null)
                d =
                        obj(
                                "id",
                                id(),
                                "_deckId",
                                identity,
                                "name",
                                index == 0 ? "Standard deck" : "Custom deck",
                                "owner",
                                null,
                                "x",
                                165 + (index % 6) * 145,
                                "y",
                                200 + (index / 6) * 150,
                                "zIndex",
                                5);
            d.add("cards", new JsonArray());
            decks.put(identity, d);
        }
        JsonArray table = new JsonArray();
        List<TabletopDatabase.CardView> records = new ArrayList<>(snapshot.cards());
        records.sort(
                Comparator.comparingLong(
                        c -> c.position() == null ? c.instanceId() : c.position()));
        for (var record : records) {
            JsonObject c = existing.getOrDefault(record.instanceId(), card(record));
            c.addProperty("name", record.name());
            c.addProperty("imageUrl", record.imageUrl());
            c.add("hand", JsonNull.INSTANCE);
            for (int i = 0; i < hands.size(); i++)
                if (Objects.equals(record.handId(), hands.get(i).handId()))
                    c.addProperty("hand", i + 1);
            if (record.deckId() != null) {
                JsonObject d = decks.get(record.deckId());
                c.addProperty("_homeDeck", str(d, "id"));
                d.getAsJsonArray("cards").add(c);
            } else {
                if (!c.has("_homeDeck"))
                    c.addProperty("_homeDeck", str(decks.values().iterator().next(), "id"));
                table.add(c);
            }
        }
        JsonArray piles = new JsonArray();
        for (JsonObject d : decks.values()) {
            List<JsonObject> ordered = objects(d.getAsJsonArray("cards"));
            Collections.reverse(ordered);
            JsonArray a = new JsonArray();
            ordered.forEach(a::add);
            d.add("cards", a);
            piles.add(d);
        }
        state.add("decks", piles);
        state.add("tableCards", table);
        bump();
    }

    /** Reclaim inactive seats after two minutes, returning their private cards before reuse. */
    private void expire() throws Exception {
        long now = System.nanoTime();
        Set<Integer> expired = new HashSet<>();
        players.values().stream()
                .filter(p -> now - p.seen() > 120_000_000_000L)
                .forEach(p -> expired.add(p.seat()));
        if (expired.isEmpty()) return;
        JsonObject old = state;
        state = state.deepCopy();
        try {
            for (JsonObject c : objects(array("tableCards")))
                if (expired.contains(hand(c))) {
                    array("tableCards").remove(c);
                    c.add("hand", JsonNull.INSTANCE);
                    c.addProperty("faceDown", true);
                    c.addProperty("id", id());
                    home(c).getAsJsonArray("cards").add(c);
                }
            for (JsonObject d : objects(array("decks"))) shuffle(d);
            save();
            bump();
            players.entrySet().removeIf(e -> expired.contains(e.getValue().seat()));
        } catch (Exception e) {
            state = old;
            throw e;
        }
    }

    // A token identifies a seat; each authenticated request refreshes its activity timer.
    private int authenticate(String token) {
        Player p = players.get(token);
        if (p == null) throw new RequestError(401, "Join the room to get a player seat");
        players.put(token, new Player(p.seat(), System.nanoTime()));
        return p.seat();
    }

    /** Build a separate response for this player without exposing hidden card identities. */
    private JsonObject view(int seat) {
        JsonObject v = state.deepCopy();
        v.addProperty("seat", seat);
        JsonArray seats = new JsonArray();
        players.values().stream().map(Player::seat).sorted().forEach(seats::add);
        v.add("occupiedSeats", seats);
        // Clients see pile counts, never the hidden order or database IDs.
        for (JsonObject d : objects(v.getAsJsonArray("decks"))) {
            d.addProperty("count", d.getAsJsonArray("cards").size());
            d.remove("cards");
            d.remove("_deckId");
        }
        for (JsonObject c : objects(v.getAsJsonArray("tableCards"))) {
            for (String key : new ArrayList<>(c.keySet())) if (key.startsWith("_")) c.remove(key);
            boolean visible =
                    hand(c) == seat || (hand(c) == 0 && !c.get("faceDown").getAsBoolean());
            c.addProperty("faceDown", !visible);
            c.addProperty("locked", hand(c) != 0 && hand(c) != seat);
            // Remove the identity itself, not just the visible image in the browser.
            if (!visible) {
                c.add("face", JsonNull.INSTANCE);
                c.add("suit", JsonNull.INSTANCE);
                c.remove("name");
                c.remove("imageUrl");
            }
        }
        return v;
    }

    // Piles draw from the end of their in-memory array. New draws start face down.
    private void draw(JsonObject deck, double x, double y, int hand) {
        JsonArray pile = deck.getAsJsonArray("cards");
        if (pile.isEmpty()) return;
        JsonObject c = pile.remove(pile.size() - 1).getAsJsonObject();
        c.addProperty("x", x);
        c.addProperty("y", y);
        c.addProperty("rotation", 0);
        c.addProperty("faceDown", true);
        c.add("hand", hand == 0 ? JsonNull.INSTANCE : JSON.toJsonTree(hand));
        raise(c);
        array("tableCards").add(c);
    }

    // Match the card center against the hand zones on the browser's 1200-by-700 board.
    private static int handAt(double x, double y) {
        double[][] zones = {
            {270, 563, 660, 125}, {270, 12, 660, 125}, {12, 168, 130, 364}, {1058, 168, 130, 364}
        };
        for (int i = 0; i < 4; i++) {
            double[] z = zones[i];
            if (x + 42 >= z[0] && x + 42 <= z[0] + z[2] && y + 60 >= z[1] && y + 60 <= z[1] + z[3])
                return i + 1;
        }
        return 0;
    }

    /** Apply one sandbox action to the candidate state supplied by request(). */
    private void act(JsonObject data, int seat) {
        String action = str(data, "action");
        JsonObject deck = deck(str(data, "deckId"), seat, false);
        if (Set.of("draw", "shuffle", "deal").contains(action)
                && !deck.get("owner").isJsonNull()
                && integer(deck, "owner") != seat)
            throw new IllegalArgumentException("Select your own deck");
        switch (action) {
            case "reset" -> {
                if (seat != 1)
                    throw new IllegalArgumentException("Only P1 can reset the whole table");
                for (JsonObject c : objects(array("tableCards"))) {
                    c.add("hand", JsonNull.INSTANCE);
                    c.addProperty("faceDown", true);
                    c.addProperty("rotation", 0);
                    c.addProperty("id", id());
                    home(c).getAsJsonArray("cards").add(c);
                }
                for (String key : List.of("tableCards", "tokens", "dice"))
                    state.add(key, new JsonArray());
                for (JsonObject d : objects(array("decks"))) shuffle(d);
            }
            case "shuffle" -> shuffle(deck);
            case "draw" ->
                    draw(
                            deck,
                            number(data, "x", deck.get("x").getAsDouble() + 105),
                            number(data, "y", deck.get("y").getAsDouble()),
                            0);
            case "deal" -> {
                for (int i = 0; i < 5; i++) {
                    draw(deck, 375 + i * 90, 578, 1);
                    draw(deck, 375 + i * 90, 14, 2);
                    draw(deck, 24, 195 + i * 62, 3);
                    draw(deck, 1090, 195 + i * 62, 4);
                }
            }
            case "moveDeck" -> {
                deck(str(deck, "id"), seat, true);
                deck.addProperty("x", Math.min(1104, number(data, "x", 0)));
                deck.addProperty("y", Math.min(566, number(data, "y", 0)));
                raise(deck);
            }
            case "addToken", "addDie" -> {
                JsonObject item =
                        obj("id", id(), "x", number(data, "x", 580), "y", number(data, "y", 320));
                JsonArray target = array(action.equals("addToken") ? "tokens" : "dice");
                if (target.size() >= 200) throw new IllegalArgumentException("Table limit reached");
                if (action.equals("addToken")) {
                    String size = data.has("size") ? str(data, "size") : "medium";
                    if (!Set.of("small", "medium", "large").contains(size))
                        throw new IllegalArgumentException("Invalid token size");
                    item.addProperty("size", size);
                    item.add("imageUrl", JsonNull.INSTANCE);
                    item.addProperty("imageName", "");
                    item.addProperty("imageRequestId", 0);
                } else {
                    int sides = data.has("sides") ? integer(data, "sides") : 6;
                    if (!Set.of(4, 6, 8, 10, 12, 20).contains(sides))
                        throw new IllegalArgumentException("Invalid die");
                    item.addProperty("sides", sides);
                    item.addProperty("value", 1);
                }
                raise(item);
                target.add(item);
            }
            default -> {
                JsonObject item = null;
                String group = "";
                for (String key : List.of("tableCards", "tokens", "dice"))
                    for (JsonObject c : objects(array(key)))
                        if (str(c, "id").equals(str(data, "id"))) {
                            item = c;
                            group = key;
                        }
                if (item == null)
                    throw new IllegalArgumentException("This piece is no longer on the table");
                if (hand(item) != 0 && hand(item) != seat)
                    throw new IllegalArgumentException(
                            "Only the owner can interact with this hand");
                boolean card = group.equals("tableCards"),
                        token = group.equals("tokens"),
                        die = group.equals("dice");
                switch (action) {
                        // Drag previews preserve ownership; the separate drop action checks hand
                        // zones.
                    case "move" -> {
                        item.addProperty("x", number(data, "x", 0));
                        item.addProperty("y", number(data, "y", 0));
                        raise(item);
                    }
                    case "drop" -> {
                        if (!card)
                            throw new IllegalArgumentException(
                                    "Only cards can be dropped into hands");
                        double x = number(data, "x", 0), y = number(data, "y", 0);
                        int destination = handAt(x, y);
                        boolean wasPrivate = hand(item) != 0;
                        item.addProperty("x", x);
                        item.addProperty("y", y);
                        item.add(
                                "hand",
                                destination == 0
                                        ? JsonNull.INSTANCE
                                        : JSON.toJsonTree(destination));
                        if (destination != 0 || wasPrivate) item.addProperty("faceDown", true);
                        raise(item);
                    }
                    case "hand" -> {
                        if (!card) throw new IllegalArgumentException("Select a card");
                        int h = integer(data, "hand");
                        if (h < 1 || h > 4) throw new IllegalArgumentException("Invalid hand");
                        int[][] pos = {{558, 578}, {558, 14}, {24, 290}, {1090, 290}};
                        item.addProperty("hand", h);
                        item.addProperty("faceDown", true);
                        item.addProperty("x", pos[h - 1][0]);
                        item.addProperty("y", pos[h - 1][1]);
                        raise(item);
                    }
                        // Explicitly flipping a private card reveals it on the shared table.
                    case "flip" -> {
                        if (!card) throw new IllegalArgumentException("Select a card");
                        item.addProperty(
                                "faceDown",
                                hand(item) == 0 && !item.get("faceDown").getAsBoolean());
                        item.add("hand", JsonNull.INSTANCE);
                    }
                    case "rotate" -> {
                        if (!card) throw new IllegalArgumentException("Select a card");
                        item.addProperty("rotation", (integer(item, "rotation") + 90) % 360);
                    }
                    case "return" -> {
                        if (!card) throw new IllegalArgumentException("Select a card");
                        array(group).remove(item);
                        item.add("hand", JsonNull.INSTANCE);
                        item.addProperty("faceDown", true);
                        item.addProperty("id", id());
                        home(item).getAsJsonArray("cards").add(item);
                    }
                    case "roll" -> {
                        if (!die) throw new IllegalArgumentException("Select a die");
                        item.addProperty(
                                "value",
                                ThreadLocalRandom.current().nextInt(1, integer(item, "sides") + 1));
                    }
                    case "delete" -> {
                        if (!token) throw new IllegalArgumentException("Select a token");
                        array(group).remove(item);
                    }
                    case "size" -> {
                        if (!token
                                || !Set.of("small", "medium", "large").contains(str(data, "size")))
                            throw new IllegalArgumentException("Invalid token size");
                        item.addProperty("size", str(data, "size"));
                    }
                    case "image" -> {
                        if (!token) throw new IllegalArgumentException("Select a token");
                        validateImage(str(data, "imageUrl"));
                        item.addProperty("imageUrl", str(data, "imageUrl"));
                        item.addProperty("imageName", str(data, "imageName"));
                    }
                    default -> throw new IllegalArgumentException("Invalid action");
                }
            }
        }
        bump();
    }

    // Check the token image format and decoded size before storing it in room memory.
    private static void validateImage(String image) {
        if (image.length() > 5_592_450
                || !image.matches("(?s)data:image/(png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]+"))
            throw new IllegalArgumentException("Choose an image up to 4 MB");
        byte[] bytes = Base64.getDecoder().decode(image.substring(image.indexOf(',') + 1));
        if (bytes.length == 0 || bytes.length > 4 * 1024 * 1024)
            throw new IllegalArgumentException("Choose an image up to 4 MB");
    }

    // Custom card artwork must already exist under this hosting session's upload directory.
    private String imagePath(JsonObject data) {
        String path = str(data, "imagePath");
        TabletopDatabase.assetUrl(path);
        if (!path.startsWith("images/custom/" + session + "/")
                || !Files.isRegularFile(assets.resolve(path)))
            throw new IllegalArgumentException("Missing uploaded image");
        return path;
    }

    /**
     * Entry point for the Python bridge. Synchronization serializes requests for this room so two
     * players cannot claim the same seat or draw the same card.
     */
    public synchronized JsonObject request(JsonObject request) throws Exception {
        expire();
        String op = str(request, "op"),
                token = str(request, "token"),
                requestId = str(request, "requestId");
        String cacheKey = token + ":" + requestId;
        if (!op.equals("join")) authenticate(token);
        // A retry returns a fresh view without repeating the original mutation.
        if (!requestId.isEmpty() && completed.containsKey(cacheKey)) {
            JsonObject receipt = completed.get(cacheKey);
            String owner = op.equals("join") ? str(receipt, "playerToken") : token;
            JsonObject result = view(authenticate(owner));
            if (op.equals("join")) result.addProperty("playerToken", owner);
            if (receipt.has("importedDeck"))
                result.add("importedDeck", receipt.get("importedDeck").deepCopy());
            return result;
        }
        JsonObject response;
        if (op.equals("join")) {
            if (!players.containsKey(token)) {
                Set<Integer> occupied = new HashSet<>();
                players.values().forEach(p -> occupied.add(p.seat()));
                int seat = 1;
                while (occupied.contains(seat)) seat++;
                if (seat > 4)
                    throw new RequestError(
                            409,
                            "Room is full (4 players). Disconnected seats are released after 2 minutes.");
                token = id();
                players.put(token, new Player(seat, System.nanoTime()));
                bump();
            }
            response = view(authenticate(token));
            response.addProperty("playerToken", token);
        } else {
            int seat = authenticate(token);
            JsonObject data =
                    request.has("data") ? request.getAsJsonObject("data") : new JsonObject();
            switch (op) {
                case "view" -> response = view(seat);
                case "auth" -> response = obj("seat", seat);
                case "export" -> {
                    JsonObject d = deck(str(data, "deckId"), seat, true);
                    JsonArray out = new JsonArray();
                    List<JsonObject> ordered = objects(d.getAsJsonArray("cards"));
                    Collections.reverse(ordered);
                    ordered.forEach(out::add);
                    if (data.has("includeInPlay") && data.get("includeInPlay").getAsBoolean())
                        for (JsonObject c : objects(array("tableCards")))
                            if (str(c, "_homeDeck").equals(str(d, "id"))) out.add(c);
                    response = obj("cards", out);
                }
                case "import" -> {
                    String operation = str(data, "operation"), mode = str(data, "mode");
                    if (!operation.matches("[a-f0-9]{32}:[a-f0-9]{16}")
                            || !Set.of("new", "append", "replace").contains(mode))
                        throw new IllegalArgumentException("Invalid import options");
                    String key = seat + ":" + operation;
                    JsonObject info = imports.get(key);
                    if (info == null) {
                        JsonObject target =
                                mode.equals("new") ? null : deck(str(data, "deckId"), seat, true);
                        if (target == null && array("decks").size() >= 16)
                            throw new IllegalArgumentException("This room supports up to 16 decks");
                        List<TabletopDatabase.DeckEntry> entries = new ArrayList<>();
                        int count = 0;
                        for (JsonObject row : objects(data.getAsJsonArray("cards"))) {
                            int quantity = integer(row, "quantity");
                            count += quantity;
                            entries.add(
                                    new TabletopDatabase.DeckEntry(
                                            str(row, "name"), imagePath(row), quantity));
                        }
                        long imported =
                                db.importCustomDeck(
                                        target == null ? 0 : target.get("_deckId").getAsLong(),
                                        entries,
                                        mode.equals("replace"));
                        refresh();
                        JsonObject d =
                                objects(array("decks")).stream()
                                        .filter(v -> v.get("_deckId").getAsLong() == imported)
                                        .findFirst()
                                        .orElseThrow();
                        if (target == null) {
                            d.addProperty("name", str(data, "name"));
                            d.addProperty("owner", seat);
                        }
                        info = obj("name", str(data, "name"), "count", count, "id", str(d, "id"));
                        imports.put(key, info);
                    }
                    response = view(seat);
                    response.add("importedDeck", info.deepCopy());
                }
                case "create" -> {
                    String name = str(data, "name").trim();
                    if (name.isEmpty() || name.codePointCount(0, name.length()) > 100)
                        throw new IllegalArgumentException("Enter a card name of 1–100 characters");
                    var record = db.createCustomCard(name, imagePath(data));
                    boolean known =
                            cards().stream()
                                    .anyMatch(
                                            c ->
                                                    c.get("_instanceId").getAsLong()
                                                            == record.instanceId());
                    if (!known) {
                        JsonObject c = card(record);
                        c.addProperty("faceDown", false);
                        c.addProperty("_homeDeck", str(deck("", 0, false), "id"));
                        raise(c);
                        array("tableCards").add(c);
                        bump();
                    }
                    response = view(seat);
                }
                case "act" -> {
                    // Work on a copy. Publish it only if validation and any database save succeed.
                    JsonObject old = state;
                    state = state.deepCopy();
                    try {
                        act(data, seat);
                        if (Set.of(
                                        "reset", "shuffle", "draw", "deal", "hand", "flip",
                                        "return", "drop")
                                .contains(str(data, "action"))) save();
                    } catch (Exception e) {
                        state = old;
                        throw e;
                    }
                    response = view(seat);
                }
                default -> throw new IllegalArgumentException("Unknown tabletop operation");
            }
        }
        // Keep small receipts instead of retaining thousands of full snapshots and images.
        if (!requestId.isEmpty() && Set.of("join", "act", "create", "import").contains(op)) {
            JsonObject receipt = new JsonObject();
            if (response.has("playerToken"))
                receipt.add("playerToken", response.get("playerToken"));
            if (response.has("importedDeck"))
                receipt.add("importedDeck", response.get("importedDeck").deepCopy());
            completed.put(cacheKey, receipt);
            while (completed.size() > 4096) completed.remove(completed.keySet().iterator().next());
        }
        return response;
    }
}
