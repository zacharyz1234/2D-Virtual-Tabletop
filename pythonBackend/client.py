"""Web and file transport for the authoritative Java tabletop service."""
import argparse
import base64
import binascii
import hashlib
import json
import re
import socket
import uuid
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, unquote, quote
from database_bridge import DatabaseClient, DatabaseUnavailable, TableRequestError
from deck_archive import MAX_DECK_BYTES, read_deck, write_deck

PORT = 8080
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_IMAGE_DATA_URL_CHARS = 4 * ((MAX_IMAGE_BYTES + 2) // 3) + len('data:image/jpeg;base64,')
MAX_REQUEST_BYTES = MAX_IMAGE_DATA_URL_CHARS + 16 * 1024
ROOT = Path(__file__).resolve().parents[1]
SERVER_ID = uuid.uuid4().hex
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


def store_image(relative, content):
    path = ROOT / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open('xb') as output:
            output.write(content)
    except FileExistsError:
        if path.read_bytes() != content:
            raise ValueError('This upload request was already used for another image')
    return relative.as_posix()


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
        return name

    def forward(self, op, data=None):
        return database.call(SERVER_ID, self.room(), 'table', op=op,
                             token=self.headers.get('X-Player-Token', ''), data=data or {})

    def upload_directory(self, seat):
        return Path('images/custom') / SERVER_ID / self.room().encode().hex() / str(seat)

    def do_GET(self):
        try:
            path = unquote(urlsplit(self.path).path)
            query = parse_qs(urlsplit(self.path).query)
            if path == '/api/invite':
                room = self.room()
                address = host_lan_ip(self.connection.getsockname()[0])
                if not address:
                    self.reply(503, dict(error='Could not find the host IP. Connect the host to Wi-Fi or Ethernet and try again.'))
                    return
                self.reply(200, dict(url=f'http://{address}:{self.server.server_port}/?room={quote(room)}'))
            elif path == '/api/table':
                self.reply(200, self.forward('view'))
            elif path == '/api/deck/export':
                result = self.forward('export', dict(deckId=query.get('deckId', [None])[0],
                                     includeInPlay=query.get('includeInPlay', ['false'])[0] == 'true'))
                payload = write_deck(query.get('name', ['Custom deck'])[0], result['cards'], ROOT,
                                     custom_only=query.get('customOnly', ['true'])[0] != 'false')
                self.send_response(200)
                self.send_header('Content-Type', 'application/zip')
                self.send_header('Content-Disposition', 'attachment; filename="custom-deck.zip"')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            elif path in ('/', '/index.html') or (path.startswith('/images/') and Path(self.translate_path(self.path)).resolve().is_relative_to(ROOT / 'images')):
                if path.startswith('/images/') and not Path(self.translate_path(self.path)).is_file():
                    self.send_error(404)
                    return
                super().do_GET()
            else:
                self.send_error(404)
        except TableRequestError as error: self.reply(error.status, dict(error=str(error)))
        except (ValueError, TypeError) as error: self.reply(400, dict(error=str(error)))
        except DatabaseUnavailable as error: self.reply(503, dict(error=str(error)))
        except OSError: self.reply(503, dict(error='Could not read files on the host'))

    def do_HEAD(self):
        self.send_error(405)

    def read_body(self, limit):
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= limit:
            raise ValueError('Request too large or empty')
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError('Incomplete upload')
        return body

    def do_POST(self):
        origin = self.headers.get('Origin')
        if origin and urlsplit(origin).netloc != self.headers.get('Host'):
            self.reply(403, dict(error='Use the table on this server'))
            return
        try:
            path = urlsplit(self.path).path
            if path == '/api/deck/import':
                self.reply(200, self.import_deck_request())
                return
            if path not in ('/api/table', '/api/join'):
                self.send_error(404)
                return
            data = json.loads(self.read_body(MAX_REQUEST_BYTES))
            if not isinstance(data, dict):
                raise ValueError('Expected an action object')
            if path == '/api/join':
                response = self.forward('join')
            elif data.get('action') == 'createCard':
                seat = self.forward('auth')['seat']
                operation = data.get('requestId', '')
                if not isinstance(operation, str) or not re.fullmatch(r'[a-f0-9]{32}', operation):
                    raise ValueError('Invalid card creation request')
                name = data.get('name')
                if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
                    raise ValueError('Enter a card name of 1–100 characters')
                kind, content = decode_image(data.get('image'))
                relative = self.upload_directory(seat) / (operation + '.' + kind)
                image_path = store_image(relative, content)
                response = self.forward('create', dict(name=name, imagePath=image_path))
            else:
                if data.get('action') == 'image':
                    decode_image(data.get('imageUrl'))
                response = self.forward('act', data)
            self.reply(200, response)
        except TableRequestError as error: self.reply(error.status, dict(error=str(error)))
        except (ValueError, TypeError) as error: self.reply(400, dict(error=str(error)))
        except DatabaseUnavailable as error: self.reply(503, dict(error=str(error)))
        except OSError: self.reply(503, dict(error='Could not store uploaded files on the host'))

    def import_deck_request(self):
        query = parse_qs(urlsplit(self.path).query)
        seat = self.forward('auth')['seat']
        payload = self.read_body(MAX_DECK_BYTES)
        operation = query.get('requestId', [''])[0]
        mode = query.get('mode', ['new'])[0]
        identity = query.get('deckId', [None])[0]
        if not re.fullmatch(r'[a-f0-9]{32}', operation) or mode not in ('new', 'append', 'replace'):
            raise ValueError('Invalid deck import options')
        title, rows = read_deck(payload)
        digest = hashlib.sha256(payload + (mode + str(identity)).encode()).hexdigest()[:16]
        directory = self.upload_directory(seat) / ('import-' + operation + '-' + digest)
        files, entries = {}, []
        for row in rows:
            if row['reference'] not in files:
                relative = directory / (str(len(files) + 1).zfill(4) + '.' + row['kind'])
                files[row['reference']] = store_image(relative, row['content'])
            entries.append(dict(name=row['name'], imagePath=files[row['reference']], quantity=row['quantity']))
        # Java rechecks the token, ownership and deck limits after the upload.
        return self.forward('import', dict(name=title, cards=entries, mode=mode, deckId=identity,
                                          operation=operation + ':' + digest))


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
