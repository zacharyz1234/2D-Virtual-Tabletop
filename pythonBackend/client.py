"""Serve the existing browser tabletop and shared LAN rooms (Python standard library)."""
import argparse
import base64
import binascii
import copy
import json
import hashlib
import math
import random
import re
import socket
import threading
import time
import uuid
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, unquote, quote
from database_bridge import DatabaseClient, DatabaseUnavailable
from deck_archive import MAX_DECK_BYTES, read_deck, write_deck

PORT = 8080
MAX_IMAGE_BYTES = 4 * 1024 * 1024
# Base64 is larger than the original file. Include its prefix and JSON metadata.
MAX_IMAGE_DATA_URL_CHARS = 4 * ((MAX_IMAGE_BYTES + 2) // 3) + len('data:image/jpeg;base64,')
MAX_REQUEST_BYTES = MAX_IMAGE_DATA_URL_CHARS + 16 * 1024
ROOT = Path(__file__).resolve().parents[1]
SERVER_ID = uuid.uuid4().hex
rooms = {}
room_lock = threading.Lock()
database = DatabaseClient()


def host_lan_ip(local_address):
    """Prefer the interface serving this player, then the host's default route."""
    if local_address != '0.0.0.0' and not local_address.startswith('127.'):
        return local_address
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            # UDP connect selects an interface without sending any packets.
            route.connect(('192.0.2.1', 80))
            address = route.getsockname()[0]
            if address != '0.0.0.0' and not address.startswith('127.'):
                return address
    except OSError:
        pass
    try:
        for address in socket.gethostbyname_ex(socket.gethostname())[2]:
            if address != '0.0.0.0' and not address.startswith('127.'):
                return address
    except OSError:
        pass
    return None


def card_from_record(card, hand_seats):
    names = ['ACE', 'TWO', 'THREE', 'FOUR', 'FIVE', 'SIX', 'SEVEN', 'EIGHT', 'NINE', 'TEN', 'JACK', 'QUEEN', 'KING']
    face_file, _, suit = Path(card['imagePath']).stem.partition('_of_')
    face_name = {'ace': 'ACE', 'jack': 'JACK', 'queen': 'QUEEN', 'king': 'KING'}.get(face_file)
    if face_file.isdigit() and 2 <= int(face_file) <= 10:
        face_name = names[int(face_file) - 1]
    standard = face_name in names and suit in ('hearts', 'diamonds', 'spades', 'clubs')
    value = names.index(face_name) + 1 if standard else 0
    return dict(id=uuid.uuid4().hex, _instanceId=card['instanceId'], name=card['name'], imageUrl=card['imageUrl'],
        suit=suit.upper() if standard else None,
        face=dict(name=face_name, value=value, isFace=value > 10, file=face_file) if standard else None,
        x=550, y=300, rotation=0, faceDown=True, hand=hand_seats.get(card['handId']), zIndex=10)


def new_table(room_name):
    result = database.call(SERVER_ID, room_name, 'open')
    snapshot = result['snapshot']
    hand_seats = {hand['handId']: seat for seat, hand in enumerate(result['hands'], 1)}
    state = dict(decks=[], tableCards=[], tokens=[], dice=[], topZIndex=10,
                 revision=0, serverId=SERVER_ID, players={}, _room=room_name)
    apply_deck_snapshot(state, result)
    return state


def all_cards(state):
    return [card for deck in state['decks'] for card in deck['cards']] + state['tableCards']


def selected_deck(state, identity=None, seat=None, manage=False):
    deck = next((deck for deck in state['decks'] if deck['id'] == identity), None) if identity else state['decks'][0]
    if deck is None: raise ValueError('This deck no longer exists')
    if manage and seat != deck['owner'] and not (deck['owner'] is None and seat == 1):
        raise ValueError('Select your own deck (only P1 manages the shared deck)')
    return deck


def home_deck(state, card):
    return next((deck for deck in state['decks'] if deck['id'] == card.get('_homeDeck')), state['decks'][0])


def save_cards(state):
    database.call(SERVER_ID, state['_room'], 'save',
        decks=[dict(deckId=deck['_deckId'], cards=[card['_instanceId'] for card in reversed(deck['cards'])]) for deck in state['decks']],
        hands=[[card['_instanceId'] for card in state['tableCards'] if card['hand'] == seat] for seat in range(1, 5)],
        table=[card['_instanceId'] for card in state['tableCards'] if card['hand'] is None])


def expire_players(state):
    candidate = copy.deepcopy(state)
    _expire_players(candidate)
    if len(candidate['players']) != len(state['players']):
        save_cards(candidate)
        state.clear()
        state.update(candidate)


def _expire_players(state):
    for token, player in list(state['players'].items()):
        if time.monotonic() - player['seen'] <= 120:
            continue
        # Return abandoned private cards before making the seat available again.
        returned = set()
        for card in list(state['tableCards']):
            if card['hand'] == player['seat']:
                state['tableCards'].remove(card)
                card.update(hand=None, faceDown=True, id=uuid.uuid4().hex)
                deck = home_deck(state, card)
                deck['cards'].append(card)
                returned.add(deck['id'])
        for deck in state['decks']:
            if deck['id'] in returned: random.shuffle(deck['cards'])
        del state['players'][token]
        state['revision'] += 1


def player_view(state, seat):
    view = {key: copy.deepcopy(value) for key, value in state.items() if key not in ('players', 'decks') and not key.startswith('_')}
    view['decks'] = [{key: copy.deepcopy(value) for key, value in deck.items() if key != 'cards' and not key.startswith('_')} | dict(count=len(deck['cards'])) for deck in state['decks']]
    view['seat'] = seat
    view['occupiedSeats'] = sorted(player['seat'] for player in state['players'].values())
    for card in view['tableCards']:
        for key in list(card):
            if key.startswith('_'): card.pop(key)
        visible = card['hand'] == seat or (card['hand'] is None and not card['faceDown'])
        card['faceDown'] = not visible
        card['locked'] = card['hand'] is not None and card['hand'] != seat
        if not visible:
            card['face'] = None
            card['suit'] = None
            card.pop('name', None)
            card.pop('imageUrl', None)
    return view


def number(data, key, default=0):
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f'Invalid {key}')
    return max(0, min(4000, value))


def hand_at(x, y):
    # Card center inside one of the 1200x700 board's CSS hand zones.
    for seat, (left, top, width, height) in enumerate([
        (270, 563, 660, 125), (270, 12, 660, 125),
        (12, 168, 130, 364), (1058, 168, 130, 364)], 1):
        if left <= x + 42 <= left + width and top <= y + 60 <= top + height:
            return seat
    return None


def recover_custom_cards(state):
    if not state.get('_pendingCustom'):
        return
    result = database.call(SERVER_ID, state['_room'], 'open')
    known = {card['_instanceId'] for card in all_cards(state)}
    seats = {hand['handId']: i for i, hand in enumerate(result['hands'], 1)}
    for record in result['snapshot']['cards']:
        if record['instanceId'] not in known:
            card = card_from_record(record, seats)
            state['topZIndex'] += 1
            card.update(faceDown=False, zIndex=state['topZIndex'], _homeDeck=state['decks'][0]['id'])
            state['tableCards'].append(card)
            state['revision'] += 1
    state.pop('_pendingCustom', None)


def apply_deck_snapshot(state, result):
    existing = {card['_instanceId']: card for card in all_cards(state)}
    seats = {hand['handId']: i for i, hand in enumerate(result['hands'], 1)}
    previous = {deck['_deckId']: deck for deck in state['decks']}
    pending = state.get('_pendingDeckImport')
    imported = result.get('importedDeckId')
    if pending and imported is None:
        imported = next((card['deckId'] for card in result['snapshot']['cards'] if card['imagePath'] == pending['imagePath']), None)
    decks = {}
    for index, identity in enumerate(result['snapshot']['deckIds']):
        deck = previous.get(identity)
        if deck is None:
            deck = dict(id=uuid.uuid4().hex, _deckId=identity, name='Standard deck' if index == 0 else 'Custom deck',
                        owner=None, x=165 + (index % 6)*145, y=200 + (index // 6)*150, zIndex=5)
        if pending and identity == imported and pending['new']:
            deck.update(name=pending['name'], owner=pending['owner'])
        deck['cards'] = []
        decks[identity] = deck
    table = []
    for record in result['snapshot']['cards']:
        card = existing.get(record['instanceId']) or card_from_record(record, seats)
        metadata = card_from_record(record, seats)
        for key in ('name', 'imageUrl', 'face', 'suit'): card[key] = metadata[key]
        card['hand'] = seats.get(record['handId'])
        if record['deckId'] is not None:
            deck = decks[record['deckId']]
            card['_homeDeck'] = deck['id']
            deck['cards'].append((record['position'], card))
        else:
            card.setdefault('_homeDeck', next(iter(decks.values()))['id'])
            table.append((record['handId'] or 0, record['position'] if record['position'] is not None else record['instanceId'], card))
    for deck in decks.values(): deck['cards'] = [card for _, card in sorted(deck['cards'], key=lambda item: item[0], reverse=True)]
    state['decks'] = list(decks.values())
    state['tableCards'] = [card for _, _, card in sorted(table, key=lambda item: (item[0], item[1]))]
    if pending and imported is not None:
        state.setdefault('_completedImports', {})[pending['key']] = (pending['name'], pending['count'], decks[imported]['id'])
    state.pop('_pendingDeckImport', None)
    state['revision'] += 1


def import_deck(state, payload, operation, mode, seat, identity=None):
    if mode not in ('new', 'replace', 'append') or not re.fullmatch(r'[a-f0-9]{32}', operation):
        raise ValueError('Invalid deck import options')
    title, rows = read_deck(payload)
    digest = hashlib.sha256(payload + (mode + str(identity)).encode()).hexdigest()[:16]
    key = str(seat) + ':' + operation + ':' + digest
    if key in state.get('_completedImports', {}): return state['_completedImports'][key]
    target = selected_deck(state, identity, seat, manage=True) if mode != 'new' else None
    if target is None and len(state['decks']) >= 16: raise ValueError('This room supports up to 16 decks')
    directory = Path('images/custom') / SERVER_ID / state['_room'].encode().hex() / str(seat) / ('import-' + operation + '-' + digest)
    files, entries = {}, []
    try:
        for row in rows:
            if row['reference'] not in files:
                relative = directory / (str(len(files) + 1).zfill(4) + '.' + row['kind'])
                path = ROOT / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.exists():
                    if path.read_bytes() != row['content']: raise ValueError('Import request already used for another image')
                else:
                    with path.open('xb') as output: output.write(row['content'])
                files[row['reference']] = relative.as_posix()
            entries.append(dict(name=row['name'], imagePath=files[row['reference']], quantity=row['quantity']))
    except OSError as error:
        raise DatabaseUnavailable('Could not store imported artwork on the host') from error
    state['_pendingDeckImport'] = dict(name=title, owner=seat, imagePath=entries[0]['imagePath'], new=target is None,
                                     key=key, count=sum(row['quantity'] for row in rows))
    result = database.call(SERVER_ID, state['_room'], 'importDeck', cards=entries, replace=mode == 'replace', deckId=target['_deckId'] if target else 0)
    apply_deck_snapshot(state, result)
    return state['_completedImports'][key]


def decode_image(image):
    if not isinstance(image, str) or len(image) > MAX_IMAGE_DATA_URL_CHARS:
        raise ValueError('Choose an image up to 4 MB')
    match = re.fullmatch(r'data:image/(png|jpeg|gif|webp);base64,([A-Za-z0-9+/=]+)', image)
    if not match:
        raise ValueError('Choose a PNG, JPEG, GIF or WebP image')
    try:
        content = base64.b64decode(match[2], validate=True)
    except binascii.Error as error:
        raise ValueError('Invalid image data') from error
    kind = match[1]
    signatures = dict(png=content.startswith(b'\x89PNG\r\n\x1a\n'), jpeg=content.startswith(b'\xff\xd8\xff'),
                      gif=content[:6] in (b'GIF87a', b'GIF89a'),
                      webp=content.startswith(b'RIFF') and content[8:12] == b'WEBP')
    if not content or len(content) > MAX_IMAGE_BYTES or not signatures[kind]:
        raise ValueError('Choose a valid image up to 4 MB')
    return kind, content


def create_custom_card(state, data, seat):
    name = data.get('name')
    operation = data.get('requestId')
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
        raise ValueError('Enter a card name of 1–100 characters')
    if not isinstance(operation, str) or not re.fullmatch(r'[a-f0-9]{32}', operation):
        raise ValueError('Invalid card creation request')
    kind, content = decode_image(data.get('image'))
    relative = Path('images/custom') / SERVER_ID / state['_room'].encode().hex() / str(seat) / (operation + '.' + kind)
    path = ROOT / relative
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if path.read_bytes() != content:
                raise ValueError('Creation request was already used for another image')
        else:
            with path.open('xb') as output:
                output.write(content)
    except OSError as error:
        raise DatabaseUnavailable('Could not store the custom card image on the host') from error
    # If the response is lost after a commit, the next request recovers the new copy.
    state['_pendingCustom'] = True
    database.call(SERVER_ID, state['_room'], 'createCard', name=name.strip(), imagePath=relative.as_posix())
    recover_custom_cards(state)


def apply_action(state, data, seat):
    if data.get('action') == 'createCard':
        create_custom_card(state, data, seat)
        return
    # Publish only after the Java transaction succeeds. Visual-only actions stay in memory.
    candidate = copy.deepcopy(state)
    _apply_action(candidate, data, seat)
    if data.get('action') in ('reset', 'shuffle', 'draw', 'deal', 'hand', 'flip', 'return', 'drop'):
        save_cards(candidate)
    state.clear()
    state.update(candidate)


def _apply_action(state, data, seat):
    """Called under the room lock: simultaneous draws cannot duplicate cards."""
    action = data.get('action')
    def raise_item(item):
        state['topZIndex'] += 1
        item['zIndex'] = state['topZIndex']
    deck = selected_deck(state, data.get('deckId'))
    if action in ('draw', 'shuffle', 'deal') and deck['owner'] not in (None, seat):
        raise ValueError('Select your own deck to draw, deal or shuffle')
    def draw(x, y, hand=None):
        if deck['cards']:
            item = deck['cards'].pop()
            item.update(x=x, y=y, faceDown=True, rotation=0, hand=hand)
            raise_item(item)
            state['tableCards'].append(item)
    if action == 'reset':
        if seat != 1: raise ValueError('Only P1 can reset the whole table')
        for card in state['tableCards']:
            card.update(hand=None, faceDown=True, rotation=0, id=uuid.uuid4().hex)
            home_deck(state, card)['cards'].append(card)
        state['tableCards'] = []
        state['tokens'] = []
        state['dice'] = []
        for pile in state['decks']: random.shuffle(pile['cards'])
    elif action == 'shuffle':
        random.shuffle(deck['cards'])
    elif action == 'draw':
        draw(number(data, 'x', deck['x'] + 105), number(data, 'y', deck['y']))
    elif action == 'deal':
        for i in range(5):
            for hand, (x, y) in enumerate([(375 + i * 90, 578), (375 + i * 90, 14), (24, 195 + i * 62), (1090, 195 + i * 62)], 1):
                draw(x, y, hand)
    elif action == 'moveDeck':
        selected_deck(state, deck['id'], seat, manage=True)
        deck.update(x=max(0, min(1104, number(data, 'x'))), y=max(0, min(566, number(data, 'y'))))
        raise_item(deck)
    elif action in ('addToken', 'addDie'):
        item = dict(id=uuid.uuid4().hex, x=number(data, 'x', 580), y=number(data, 'y', 320))
        if action == 'addToken':
            size = data.get('size', 'medium')
            if size not in ('small', 'medium', 'large'):
                raise ValueError('Invalid token size')
            item.update(size=size, imageUrl=None, imageName='', imageRequestId=0)
            target = state['tokens']
        else:
            sides = data.get('sides', 6)
            if type(sides) is not int or sides not in (4, 6, 8, 10, 12, 20):
                raise ValueError('Invalid die')
            item.update(sides=sides, value=1)
            target = state['dice']
        if len(target) >= 200:
            raise ValueError('Table limit reached')
        raise_item(item)
        target.append(item)
    else:
        item = next((item for group in ('tableCards', 'tokens', 'dice') for item in state[group] if item['id'] == data.get('id')), None)
        if item is None:
            raise ValueError('This piece is no longer on the table')
        if item.get('hand') is not None and item['hand'] != seat:
            raise ValueError('Only the owner can interact with this hand')
        if action == 'move':
            x, y = number(data, 'x'), number(data, 'y')
            item.update(x=x, y=y)
            # Moving a private card keeps its owner and visibility unchanged.
            raise_item(item)
        elif action == 'drop':
            x, y = number(data, 'x'), number(data, 'y')
            if item not in state['tableCards']:
                raise ValueError('Only cards can be dropped into hands')
            destination = hand_at(x, y)
            was_private = item['hand'] is not None
            item.update(x=x, y=y, hand=destination)
            if destination is not None or was_private:
                item['faceDown'] = True
            raise_item(item)
        elif action == 'hand' and item in state['tableCards']:
            hand = data.get('hand')
            if type(hand) is not int or hand not in (1, 2, 3, 4):
                raise ValueError('Invalid hand')
            x, y = [(558, 578), (558, 14), (24, 290), (1090, 290)][hand - 1]
            item.update(hand=hand, faceDown=True, x=x, y=y)
            raise_item(item)
        elif action == 'flip' and item in state['tableCards']:
            if item['hand'] is not None:
                # Explicitly flipping plays the private card face up for everyone.
                item.update(hand=None, faceDown=False)
            else:
                item['faceDown'] = not item['faceDown']
        elif action == 'rotate' and item in state['tableCards']:
            item['rotation'] = (item['rotation'] + 90) % 360
        elif action == 'return' and item in state['tableCards']:
            state['tableCards'].remove(item)
            item.update(hand=None, faceDown=True, id=uuid.uuid4().hex)
            home_deck(state, item)['cards'].append(item)
        elif action == 'roll' and item in state['dice']:
            item['value'] = random.randint(1, item['sides'])
        elif action == 'delete' and item in state['tokens']:
            state['tokens'].remove(item)
        elif action == 'size' and item in state['tokens'] and data.get('size') in ('small', 'medium', 'large'):
            item['size'] = data['size']
        elif action == 'image' and item in state['tokens']:
            image = data.get('imageUrl', '')
            decode_image(image)
            item.update(imageUrl=image, imageName=str(data.get('imageName', ''))[:200])
        else:
            raise ValueError('Invalid action')
    state['revision'] += 1


class TabletopHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, *args):
        pass

    def reply(self, status, body):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def room(self):
        name = parse_qs(urlsplit(self.path).query).get('room', ['main'])[0]
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,40}', name):
            raise ValueError('Room must be 1–40 letters, numbers, underscores or hyphens')
        if name not in rooms:
            if len(rooms) >= 100:
                raise ValueError('Room limit reached; restart the server')
            rooms[name] = new_table(name)
        recover_custom_cards(rooms[name])
        if rooms[name].get('_pendingDeckImport'):
            apply_deck_snapshot(rooms[name], database.call(SERVER_ID, name, 'open'))
        return rooms[name]

    def player(self, state):
        expire_players(state)
        token = self.headers.get('X-Player-Token', '')
        player = state['players'].get(token)
        if not player:
            raise PermissionError('Join the room to get a player seat')
        player['seen'] = time.monotonic()
        return player['seat']

    def do_GET(self):
        path = unquote(urlsplit(self.path).path)
        if path == '/api/invite':
            room = parse_qs(urlsplit(self.path).query).get('room', ['main'])[0]
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,40}', room):
                self.reply(400, dict(error='Invalid room name'))
                return
            address = host_lan_ip(self.connection.getsockname()[0])
            if not address:
                self.reply(503, dict(error='Could not find the host IP. Connect the host to Wi-Fi or Ethernet and try again.'))
                return
            self.reply(200, dict(url=f'http://{address}:{self.server.server_port}/?room={quote(room)}'))
        elif path == '/api/deck/export':
            try:
                query = parse_qs(urlsplit(self.path).query)
                with room_lock:
                    state = self.room()
                    seat = self.player(state)
                    deck = selected_deck(state, query.get('deckId', [None])[0], seat, manage=True)
                    cards = copy.deepcopy(list(reversed(deck['cards'])))
                    if query.get('includeInPlay', ['false'])[0] == 'true':
                        cards.extend(copy.deepcopy([card for card in state['tableCards'] if card.get('_homeDeck') == deck['id']]))
                payload = write_deck(query.get('name', ['Custom deck'])[0], cards, ROOT,
                                     custom_only=query.get('customOnly', ['true'])[0] != 'false')
                self.send_response(200)
                self.send_header('Content-Type', 'application/zip')
                self.send_header('Content-Disposition', 'attachment; filename="custom-deck.zip"')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except PermissionError as error: self.reply(401, dict(error=str(error)))
            except ValueError as error: self.reply(400, dict(error=str(error)))
            except DatabaseUnavailable as error: self.reply(503, dict(error=str(error)))
            except OSError: self.reply(503, dict(error='Could not read deck artwork on the host'))
        elif path == '/api/table':
            try:
                with room_lock:
                    state = self.room()
                    snapshot = player_view(state, self.player(state))
                self.reply(200, snapshot)
            except PermissionError as error:
                self.reply(401, dict(error=str(error)))
            except ValueError as error:
                self.reply(400, dict(error=str(error)))
            except DatabaseUnavailable as error:
                self.reply(503, dict(error=str(error)))
        elif path in ('/', '/index.html') or (path.startswith('/images/') and Path(self.translate_path(self.path)).resolve().is_relative_to(ROOT / 'images')):
            if path.startswith('/images/') and not Path(self.translate_path(self.path)).is_file():
                self.send_error(404)
                return
            super().do_GET()
        else:
            self.send_error(404)

    def do_HEAD(self):
        self.send_error(405)

    def do_POST(self):
        path = urlsplit(self.path).path
        if path == '/api/deck/import':
            self.import_deck_request()
            return
        if path not in ('/api/table', '/api/join'):
            self.send_error(404)
            return
        origin = self.headers.get('Origin')
        if origin and urlsplit(origin).netloc != self.headers.get('Host'):
            self.reply(403, dict(error='Use the table on this server'))
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= MAX_REQUEST_BYTES:
                raise ValueError('Request too large or empty')
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError('Expected an action object')
            with room_lock:
                state = self.room()
                if path == '/api/join':
                    expire_players(state)
                    token = self.headers.get('X-Player-Token', '')
                    if token not in state['players']:
                        occupied = {player['seat'] for player in state['players'].values()}
                        seat = next((seat for seat in range(1, 5) if seat not in occupied), None)
                        if seat is None:
                            self.reply(409, dict(error='Room is full (4 players). Disconnected seats are released after 2 minutes.'))
                            return
                        token = uuid.uuid4().hex
                        state['players'][token] = dict(seat=seat, seen=time.monotonic())
                        state['revision'] += 1
                    player = state['players'][token]
                    player['seen'] = time.monotonic()
                    snapshot = player_view(state, player['seat'])
                    snapshot['playerToken'] = token
                else:
                    seat = self.player(state)
                    apply_action(state, data, seat)
                    snapshot = player_view(state, seat)
            self.reply(200, snapshot)
        except PermissionError as error:
            self.reply(401, dict(error=str(error)))
        except (ValueError, TypeError) as error:
            self.reply(400, dict(error=str(error)))
        except DatabaseUnavailable as error:
            self.reply(503, dict(error=str(error)))

    def import_deck_request(self):
        origin = self.headers.get('Origin')
        if origin and urlsplit(origin).netloc != self.headers.get('Host'):
            self.reply(403, dict(error='Use the table on this server')); return
        try:
            query = parse_qs(urlsplit(self.path).query)
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= MAX_DECK_BYTES: raise ValueError('Deck ZIP must be at most 256 MB')
            # Authenticate before reading the archive, then recheck after upload.
            with room_lock:
                state = self.room()
                seat = self.player(state)
                session = self.headers.get('X-Player-Token', '')
            payload = self.rfile.read(length)
            if len(payload) != length: raise ValueError('Incomplete deck upload')
            with room_lock:
                state = self.room()
                # Recheck the seat after the upload in case its session expired.
                if session not in state['players'] or self.player(state) != seat:
                    raise PermissionError('Rejoin the room to import a deck')
                title, count, identity = import_deck(state, payload, query.get('requestId', [''])[0],
                                           query.get('mode', ['new'])[0], seat, query.get('deckId', [None])[0])
                response = player_view(state, seat)
                response['importedDeck'] = dict(name=title, count=count, id=identity)
            self.reply(200, response)
        except PermissionError as error: self.reply(401, dict(error=str(error)))
        except (ValueError, TypeError) as error: self.reply(400, dict(error=str(error)))
        except DatabaseUnavailable as error: self.reply(503, dict(error=str(error)))


def host_room(port=PORT):
    database.health()
    with ThreadingHTTPServer(('0.0.0.0', port), TabletopHandler) as server:
        print(f'Open http://localhost:{port}/ in your browser.')
        print(f'Other players: open http://<host LAN IP>:{port}/ on the same network.')
        print('Use the same ?room=name link to share a table. Ctrl+C stops hosting.')
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def join_room():
    host = input('Host IP: ').strip() or '127.0.0.1'
    webbrowser.open(f'http://{host}:{PORT}/')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=PORT)
    parser.add_argument('--join', action='store_true', help='Open a hosted table in your browser')
    parser.add_argument('--database-url', default='http://127.0.0.1:8081', help='Local Java database service URL')
    args = parser.parse_args()
    if args.join:
        join_room()
    else:
        database = DatabaseClient(args.database_url)
        try:
            host_room(args.port)
        except DatabaseUnavailable as error:
            parser.exit(1, str(error) + '\n')
