# 2D Virtual Tabletop

A browser-based tabletop sandbox with cards, tokens, dice, and shared rooms for
up to four players on the same local network.

## Available features

- Shared cards, tokens, and dice with movement synchronized between players.
- Custom card creation with a name and uploaded image. Recommended artwork:
  **700 × 1000 pixels**, portrait; images can be up to **4 MB**.
- Card context menus for flipping, rotating, transferring to a hand, and returning
  to the original deck. Dropping a card into a hand hides its face from other players.
- Token context menus for image uploads, Small/Medium/Large sizes, and deletion.
- Portable deck ZIP imports and exports containing names, images, and quantities.
- Separate player-owned decks, multiple ZIP imports at once, and movable piles.
  Each room supports up to **16 piles**, including the shared standard deck.
- A deck selector for drawing, dealing, shuffling, and exporting a specific pile.
- Java/JDBC and SQLite storage for card definitions, copies, separate deck orders,
  and hands. Import validation and transactions protect existing card state.

## Current app components

| Component | Purpose | Needed to play in the browser? |
| --- | --- | --- |
| `pythonBackend/client.py` | Serves the page, image files, and shared room API. | Yes, on the host's computer. |
| `index.html` | Browser interface for cards, tokens, dice, and player hands. | Yes; open it through the Python server. |
| `virtualTabletop/database/` | Local Java HTTP service and SQLite storage for card definitions, copies, deck order, and hands. | Yes, on the host's computer. |
| `virtualTabletop/TabletopState.java` | Authoritative tabletop state, seats, permissions, private views, cards, tokens, and dice. | Yes; loaded by the Java service. |
| `virtualTabletop/Game.java` and `Main.java` | Original Java console game, preserved unchanged. | No; runs separately. |

**The app uses Browser → Python room server → local Java service → SQLite.**
Java owns live room state and validates all tabletop actions. `TabletopState` is a sandbox
state manager: it has no turn order, scoring, win conditions, or game-specific rules.
It assigns P1–P4 seats, checks ownership, filters private card identities, and updates
cards, decks, tokens and dice. Card location changes are saved transactionally through
JDBC before Java publishes the new state. Failed actions leave the previous state intact.

Python serves the frontend and images, detects the invite IP, validates/stores uploaded
files, and reads/writes portable ZIP archives. It forwards authenticated requests to
Java; it no longer keeps a second copy of room state or calculates tabletop actions.
The browser handles input and rendering, including optimistic drag previews, and polls
for Java's player-specific snapshot. Retried requests carry the same ID so Java can
avoid repeating a successful mutation (the latest 4,096 receipts per room are retained).

Live coordinates, token images, dice, seats, and deck ownership are held in Java memory.
Full visual-state restoration and table-background selection are not implemented.
Restart both services together after backend changes. On a Java restart, recovered
in-play cards are placed face down with no hand owner, so newly assigned seats cannot
inherit someone else's private hand. Export custom decks before ending a session.

## Requirements

To host the browser app:

- Python 3.10 or newer, available as `python` in your terminal.
- A current browser such as Chrome, Edge, or Firefox.
- The complete repository, including the `images` folder.
- JDK 17 or newer for the Java database service.

Joining players only need a browser and access to the host on the same network.
They do not need Python, Java, SQLite, or a copy of the repository.

The included Maven
wrapper downloads Maven and Java dependencies on first use, so that first build
requires internet access. A separate Maven or SQLite installation is not required.

The Python server uses only the Python standard library; no `pip install`, Node.js,
or frontend build step is required.

## 1. Start the browser app

Open PowerShell in the project root: the folder containing `index.html`,
`pom.xml`, and `pythonBackend`.

### Terminal 1: start Java database service

From the project root:

```powershell
java -version
javac -version
.\mvnw.cmd compile exec:java "-Dexec.mainClass=virtualTabletop.database.DatabaseServer"
```

Leave this terminal running. Wait for
`Java database service: http://127.0.0.1:8081` before starting Python.
The service is local to the host; joining players never connect to port 8081.

### Terminal 2: start the web/room server

Open another terminal in the same project root:

```powershell
python --version
python pythonBackend/client.py
```

If Windows recognizes `py` instead of `python`, use `py --version` and
`py pythonBackend/client.py` instead.

Keep both terminals running. Open [http://localhost:8080/](http://localhost:8080/)
in your browser. The page joins the default room and displays your assigned
player seat in the connection status.

Do not double-click `index.html` or use `python -m http.server`/VS Code Live
Server for gameplay. The page requires the room API provided by
`pythonBackend/client.py`; a static file server cannot supply it.

To stop hosting, press **Ctrl+C** in the Python terminal, then in the Java
terminal. Token images and visual state are held in Java memory. Each new Python
hosting run starts a new session; restoring an old table is not implemented.
SQLite files are retained under `data/rooms/<session-id>/<encoded-room>.db`.
Room names are hex-encoded in filenames to avoid Windows filename collisions.

### Teammates updating an existing checkout

1. Export any custom decks you want to reuse before ending the hosting session.
2. Stop the Python and Java services with **Ctrl+C**, then run `git pull` from the
   project root to download the latest committed changes.
3. Restart Java using the Terminal 1 command above. Its `compile` step builds the
   updated database code and Maven downloads any missing dependencies.
4. Restart Python using the Terminal 2 command above.
5. Refresh each player's browser. Use **Ctrl+F5** if the old interface still appears.

No manual SQL migration, `pip install`, or separate SQLite installation is needed.
Generated databases and uploaded artwork are ignored by Git. Share exported deck
ZIPs to reuse custom cards on another host; importing players do not need to copy
database files or manually install the deck images.

## 2. Invite other players

1. Connect the host and joining players to the same Wi-Fi or local network.
2. On the host's tabletop page, click **Invite players**.
3. Copy the generated link and send it to the other players.
4. Each player opens that same link in their browser.

The link uses the host's LAN address, for example:

```text
http://192.168.1.25:8080/?room=main
```

`localhost` always means the computer opening the link, so joining players must
use the host's LAN address rather than their own `localhost`.

Each room has four seats, assigned as players join. Other players' hand cards
are hidden and cannot be manipulated by you. An inactive seat is released after
about two minutes when the server next processes room activity. Use separate
browsers or browser profiles to test multiple players on one computer.

### Separate rooms

Change the `room` value to create or join a different room on the same server:

```text
http://localhost:8080/?room=game-night
```

Use 1–40 letters, numbers, underscores, or hyphens for the room name. Players
must use the same host, port, and room name to share a table. Invite links from
that page include its current room name.

### A different port

If port 8080 is already in use:

```powershell
python pythonBackend/client.py --port 8082
```

Open [http://localhost:8082/](http://localhost:8082/) and share the invite link
from that page. All joining players must use the new port too.
Keep Python and Java on different ports; Java uses 8081 by default.

This setup supports LAN play. It does not provide public internet hosting or
automatic router configuration.

If Java's port 8081 is occupied, start it on another port and point Python to it:

```powershell
# Terminal 1
.\mvnw.cmd compile exec:java "-Dexec.mainClass=virtualTabletop.database.DatabaseServer" "-Dexec.args=8091"
# Terminal 2
python pythonBackend/client.py --database-url http://127.0.0.1:8091
```

## 3. Tabletop controls

| Control | Action |
| --- | --- |
| Draw Card / click a deck | Draws from the selected or clicked pile onto the shared table. |
| Create Card | Enter a name and upload an image to create one custom card on the shared table. |
| Import Deck / Export Deck | Each player imports their own decks or exports their selected deck as a ZIP containing card names, quantities, and images. |
| Deck selector | Selects the pile used by Draw Card, Deal, Shuffle, append/replace imports, and Export. |
| Drag a deck | Moves your own pile for everyone. P1 can also move the shared standard deck. Arrow keys move a focused pile. |
| Deal 4 Players (5) | Deals from the selected pile, up to five cards to each of the four hand zones. |
| Shuffle Deck | Shuffles the cards remaining in the selected pile. |
| Drag a card, token, or die | Moves that piece on the shared board. Drop a card with its center inside a hand zone to assign it to that player. |
| Right-click or double-click a card | Opens a context menu for flipping, rotating, hand transfers, and returning to the deck. |
| Flip a card in your hand | Plays that private card face up onto the shared table. |
| Add Token | Creates a token using the selected Small, Medium, or Large size. |
| Right-click a token | Opens Upload image, size selection, and Delete token. |
| Add Die | Creates a die using the selected number of sides. |
| Click a die | Rolls it. |
| Gather All & Reset | P1 returns cards to their original separate decks, shuffles each deck, and removes tokens and dice. Card definitions are preserved. |

Token uploads support PNG, JPEG, GIF, and WebP, up to 4 MB (4,194,304 bytes).
Uploaded token images are shared through the room server and held in memory;
they are not stored in SQLite. The original image file on your computer is
not deleted when you delete its token.

Custom cards accept the same image formats and size limit, plus a name of up to
100 characters. Their artwork is saved under `images/custom/` on the host, and
their names and image paths are stored in the room's SQLite database. Generated
artwork is ignored by Git. Cards created by another player are shared through
the host's image route; joining players need no local copy of the file.
Gather All & Reset keeps custom cards and their definitions, returning imported
cards to their original piles. Individually created custom cards use the shared pile.

For custom card artwork, **700 × 1000 pixels, portrait (7:10)** fits the card
best. Other sizes are fitted without cropping. The creation dialog includes
this recommendation.

### Import and export custom decks

Every player can import their own decks. **Import Deck** accepts multiple ZIPs;
the default **Create separate new decks for me** makes one pile per file, labeled
with your player seat and the deck name. For example, P1 and P2 can each import
their own Magic deck and keep separate draw piles on the same table. Up to 16
piles can exist in a room, including the shared standard deck.

For a two-player Magic game:

1. P1 clicks **Import Deck**, chooses their ZIP, keeps **Create separate new decks
   for me**, and imports it.
2. P2 does the same from their own browser with their own deck ZIP.
3. Each imported pile shows its owner's seat, deck name, and remaining card count.
   The importing player's most recently imported pile is selected automatically.
4. Each player drags their pile to a convenient spot, shuffles it, and draws from
   it. Drag drawn cards into that player's hand zone to keep their faces private.

Drag your pile to move it; everyone sees its new location. Clicking a pile selects
it and draws one card if it is yours or shared. Dragging does not draw a card.
Use the **Deck** selector to select a pile without drawing. The selected pile is
outlined. Draw, Deal, and Shuffle affect only that pile. Other players can select
your deck to see its name/count, but cannot draw, shuffle, move, replace, or export
it. Everyone can draw/deal/shuffle the shared standard deck; P1 can also manage it.

Click **Export Deck** to download the selected deck's images and `deck.json`.
By default it includes that deck's custom cards in the draw pile, on the table,
and in hands. You can instead export only the remaining draw pile or include
standard artwork too.
The file contains card definitions and quantities, not positions or hand ownership.

For a single ZIP, you can instead replace the selected deck's remaining draw pile
or add cards to its bottom. You must own that pile (P1 manages the shared pile).
Cards already in hands or on the table stay where they are. Import preserves
file order and repeated copies; shuffle afterward
if desired. Imported artwork is stored on the host and served to joining players.
Returning a card uses its original pile, regardless of which deck is selected.
Exporting first lets you reuse a custom deck in another room or hosting session.
Names, ownership, positions, and original-pile associations are kept for the current
hosting session; restoring those details after a host restart is still deferred.
Multiple ZIPs import individually: if a later file fails, earlier successful piles
remain. Retrying the same selection in the open dialog avoids duplicate imports.

To prepare a deck yourself, put `deck.json` at the ZIP root with the referenced
image files. For example:

```text
my-deck.zip
  deck.json
  images/lightning-bolt.png
  images/forest.png
```

```json
{
  "format": "2d-vtt-deck",
  "version": 1,
  "name": "My Magic deck",
  "cards": [
    {"name": "Lightning Bolt", "image": "images/lightning-bolt.png", "quantity": 4},
    {"name": "Forest", "image": "images/forest.png", "quantity": 2}
  ]
}
```

Supply your own image files. This format does not fetch artwork from card names
or import third-party website deck lists directly. Limits: 500 card copies per
bundle, 4 MB per image, and 256 MB for both the ZIP and its expanded contents.
Names allow up to 100 characters; quantities must be positive whole numbers.
Supported images are PNG, JPEG, GIF, and WebP. Invalid bundles are rejected before
changing the live deck; database changes commit together in one transaction.

Hand-zone borders highlight during card dragging. Once dropped into a hand,
the owner sees the card face; other players receive a face-down, locked card
without its name or image URL. Only the owner can move it out. Dropping it back
onto the open table keeps it face down until someone explicitly flips it.

## 4. Run the Java/SQLite component

The Java service automatically initializes and seeds a separate database when
each room is first opened. The following optional command creates or inspects
the standalone development catalog, `data/tabletop.db`; this file is not the
live room database used by the browser server.

From the project root in PowerShell:

```powershell
java -version
javac -version
.\mvnw.cmd compile
.\mvnw.cmd compile exec:java "-Dexec.mainClass=virtualTabletop.database.DatabaseMain"
```

The last command initializes `data/tabletop.db` and registers the included
52 standard card definitions. A new database should print:

```text
Database ready: ...data...tabletop.db
Card definitions: 52
Current decks: 0
Hands: 0
Background: none
```

Existing databases can show different totals. Re-running the initializer reuses
matching standard image paths and preserves existing custom definitions, decks,
and hands. It does not start a server or create a live game.

The `data` folder is ignored by Git, so each developer creates their own local
database. Do not expect another teammate's populated database to arrive with
`git pull`.

To initialize a different database while using the repository as the asset root:

```powershell
.\mvnw.cmd compile exec:java "-Dexec.mainClass=virtualTabletop.database.DatabaseMain" "-Dexec.args=data/my-host.db ."
```

On macOS/Linux, replace `.\mvnw.cmd` with `sh mvnw`.

The Java database methods support card definitions/copies, live decks, hands,
ordering, table draws, transfers, gathering, and background image references.
See the [database guide](database/README.md) and
[TabletopDatabase explanation](virtualTabletop/database/TabletopDatabase.md)
for the method contracts and frontend integration details.

## 5. Run the Java console prototype (optional)

```powershell
.\mvnw.cmd compile exec:java "-Dexec.mainClass=virtualTabletop.Main"
```

This starts the earlier text-based game in the terminal. Enter numeric menu
choices when prompted. Some game actions are still placeholders. It does not
start the browser server or use the SQLite card catalog.

To print the standard deck with the original visualization utility:

```powershell
.\mvnw.cmd compile exec:java "-Dexec.mainClass=virtualTabletop.CardTest"
```


## Troubleshooting

| Problem | What to check |
| --- | --- |
| `python` is not recognized | Try `py`; otherwise install Python and make it available on PATH, then reopen PowerShell. |
| Page says to start Python or cannot reach the host | Keep both Java and Python running and open Python's HTTP address. Restart both after pulling backend changes, then refresh the page. |
| Python says to start Java / page reports a database error | Start `DatabaseServer` first; check Java's terminal and Python's `--database-url`. No card changes are published when a database save fails. |
| Page opens but API requests fail | Make sure the address belongs to `pythonBackend/client.py`, not Live Server or a static HTTP server. |
| Another player cannot connect | Check the host's LAN IP, port, same-network connection, and firewall permission for Python on the intended private network. Guest Wi-Fi may prevent devices from reaching each other. |
| Room is full | Use the intended four players, wait for inactive seats to expire, or use a different room name. |
| Deck buttons are disabled | Select your own pile with the Deck selector. Another player's pile cannot be drawn from, shuffled, dealt, or exported by you. P1 also manages the shared pile; only P1 can reset the whole table. |
| Import fails | Use a ZIP with `deck.json` at its root and all referenced images. Check the limits above. Multiple-file imports require the separate-new-decks option; append/replace accepts one ZIP and a pile you manage. |
| Export reports no matching cards | Select a populated custom deck, include cards in play if needed, or uncheck Custom cards only to include the standard artwork. |
| New hosting session has no old custom piles | Host-restart restoration is not implemented. Import previously exported deck ZIPs to recreate the piles. |
| Image files are missing | Keep the included `images` directory with the repository. Run database initialization from the project root or supply the correct asset root. |
| `java`/`javac` is missing or reports a version below 17 | Install a JDK 17+ and check PATH/`JAVA_HOME`; reopen the terminal afterward. |
| First Maven run cannot download dependencies | Check internet access and proxy configuration; retry once connectivity is available. |
| VS Code shows Java package/dependency errors | Open the root containing `pom.xml`, let Maven import finish, and run **Java: Clean Java Language Server Workspace** from the Command Palette if needed. |

## Main files

```text
index.html                                  Browser tabletop
pythonBackend/client.py                     Active web/LAN room server
images/Card Face Textures/                  Included card artwork
virtualTabletop/                            Original Java classes plus separate TabletopState sandbox
virtualTabletop/database/                   Java/JDBC database layer
virtualTabletop/database/DatabaseServer.java Local database HTTP service
pythonBackend/database_bridge.py            Python-to-Java HTTP adapter (no Python SQL)
pythonBackend/deck_archive.py               Portable deck ZIP validation and packaging
database/schema.sql                        Initial SQLite schema
database/README.md                         Database integration guide
pom.xml, mvnw, mvnw.cmd                     Java build/dependency setup
data/tabletop.db                            Local database (generated, ignored by Git)
data/rooms/                                 Per-session room databases (generated, ignored by Git)
```

Use the top-level `pythonBackend/client.py`. The file under
`virtualTabletop/src/pythonBackend/` is an empty older placeholder.
