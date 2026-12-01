package virtualTabletop.database;

import java.nio.file.Path;

/** Initializes a host database and registers the included artwork without starting a game. */
public final class DatabaseMain {
    private DatabaseMain() { }

    public static void main(String[] args) throws Exception {
        if (args.length > 2) { throw new IllegalArgumentException("Usage: DatabaseMain [database-file] [asset-root]"); }
        Path file = Path.of(args.length == 0 ? "data/tabletop.db" : args[0]);
        Path assetRoot = Path.of(args.length < 2 ? "." : args[1]);
        try (TabletopDatabase database = TabletopDatabase.open(file)) {
            database.seedStandardCards(assetRoot);
            System.out.println("Database ready: " + file.toAbsolutePath().normalize());
            System.out.println("Card definitions: " + database.listCardDefinitions().size());
            System.out.println("Current decks: " + database.listDeckIds().size());
            System.out.println("Hands: " + database.listHands().size());
            System.out.println("Background: " + database.getBackgroundImagePath().orElse("none"));
        }
    }
}
