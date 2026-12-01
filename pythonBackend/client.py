"""Serve the existing browser tabletop and shared LAN rooms (Python standard library)."""
import argparse
import copy
import json
import math
import random
import re
import socket
import threading
import uuid
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, unquote, quote

PORT = 8080
ROOT = Path(__file__).resolve().parents[1]
SERVER_ID = uuid.uuid4().hex
rooms = {}
room_lock = threading.Lock()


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


def new_table():
    deck = []
    names = ['ACE', 'TWO', 'THREE', 'FOUR', 'FIVE', 'SIX', 'SEVEN', 'EIGHT', 'NINE', 'TEN', 'JACK', 'QUEEN', 'KING']
    for suit in ['HEARTS', 'DIAMONDS', 'SPADES', 'CLUBS']:
        for value, name in enumerate(names, 1):
            deck.append(dict(id=f'card_{suit}_{name}', suit=suit,
                face=dict(name=name, value=value, isFace=value > 10,
                          file=name.lower() if value == 1 or value > 10 else str(value)),
                x=165, y=250, rotation=0, faceDown=False, zIndex=10))
    random.shuffle(deck)
    return dict(deck=deck, tableCards=[], tokens=[], dice=[], topZIndex=10, revision=0, serverId=SERVER_ID)


def number(data, key, default=0):
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f'Invalid {key}')
    return max(0, min(4000, value))


def apply_action(state, data):
    """Called under the room lock: simultaneous draws cannot duplicate cards."""
    action = data.get('action')
    def raise_item(item):
        state['topZIndex'] += 1
        item['zIndex'] = state['topZIndex']
    def draw(x, y):
        if state['deck']:
            item = state['deck'].pop()
            item.update(x=x, y=y, faceDown=True, rotation=0)
            raise_item(item)
            state['tableCards'].append(item)
    if action == 'reset':
        revision = state['revision']
        state.clear()
        state.update(new_table(), revision=revision)
    elif action == 'shuffle':
        random.shuffle(state['deck'])
    elif action == 'draw':
        draw(number(data, 'x', 550), number(data, 'y', 300))
    elif action == 'deal':
        for i in range(5):
            for x, y in [(375 + i * 90, 578), (375 + i * 90, 14), (24, 195 + i * 62), (1090, 195 + i * 62)]:
                draw(x, y)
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
        if action == 'move':
            x, y = number(data, 'x'), number(data, 'y')
            item.update(x=x, y=y)
            raise_item(item)
        elif action == 'flip' and item in state['tableCards']:
            item['faceDown'] = not item['faceDown']
        elif action == 'rotate' and item in state['tableCards']:
            item['rotation'] = (item['rotation'] + 90) % 360
        elif action == 'return' and item in state['tableCards']:
            state['tableCards'].remove(item)
            state['deck'].append(item)
        elif action == 'roll' and item in state['dice']:
            item['value'] = random.randint(1, item['sides'])
        elif action == 'delete' and item in state['tokens']:
            state['tokens'].remove(item)
        elif action == 'size' and item in state['tokens'] and data.get('size') in ('small', 'medium', 'large'):
            item['size'] = data['size']
        elif action == 'image' and item in state['tokens']:
            image = data.get('imageUrl', '')
            if not isinstance(image, str) or len(image) > 750000 or not re.fullmatch(r'data:image/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]+', image):
                raise ValueError('Use a PNG, JPEG, GIF or WebP image under 500 KB')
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
            rooms[name] = new_table()
        return rooms[name]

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
        elif path == '/api/table':
            try:
                with room_lock:
                    state = copy.deepcopy(self.room())
                self.reply(200, state)
            except ValueError as error:
                self.reply(400, dict(error=str(error)))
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
        if urlsplit(self.path).path != '/api/table':
            self.send_error(404)
            return
        origin = self.headers.get('Origin')
        if origin and urlsplit(origin).netloc != self.headers.get('Host'):
            self.reply(403, dict(error='Use the table on this server'))
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 800000:
                raise ValueError('Request too large or empty')
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError('Expected an action object')
            with room_lock:
                state = self.room()
                apply_action(state, data)
                snapshot = copy.deepcopy(state)
            self.reply(200, snapshot)
        except (ValueError, TypeError) as error:
            self.reply(400, dict(error=str(error)))


def host_room(port=PORT):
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
    args = parser.parse_args()
    if args.join:
        join_room()
    else:
        host_room(args.port)
