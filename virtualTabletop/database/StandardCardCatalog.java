package virtualTabletop.database;

import java.util.ArrayList;
import java.util.List;

/** The 52 standard files already used by index.html, excluding alternate artwork and jokers. */
final class StandardCardCatalog {
    record Entry(String name, String imagePath) { }

    private StandardCardCatalog() { }

    static List<Entry> entries() {
        String[] suits = {"Hearts", "Diamonds", "Spades", "Clubs"};
        String[] faces = {"Ace", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight",
                "Nine", "Ten", "Jack", "Queen", "King"};
        String[] files = {"ace", "2", "3", "4", "5", "6", "7", "8", "9", "10", "jack", "queen", "king"};
        List<Entry> result = new ArrayList<>();
        for (String suit : suits) {
            for (int i = 0; i < faces.length; i++) {
                result.add(new Entry(faces[i] + " of " + suit,
                        "images/Card Face Textures/" + files[i] + "_of_"
                                + suit.toLowerCase(java.util.Locale.ROOT) + ".png"));
            }
        }
        return List.copyOf(result);
    }
}
