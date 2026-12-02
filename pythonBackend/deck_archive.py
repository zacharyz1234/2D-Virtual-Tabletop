"""Portable deck ZIP files: deck.json plus local image files. Never extract ZIP paths."""
import io
import json
import stat
import zipfile
from urllib.parse import unquote, urlsplit

MAX_DECK_BYTES = 256 * 1024 * 1024
MAX_CARDS = 500
MAX_IMAGE_BYTES = 4 * 1024 * 1024
FORMAT = '2d-vtt-deck'


def image_format(content):
    if content.startswith(b'\x89PNG\r\n\x1a\n'): return 'png'
    if content.startswith(b'\xff\xd8\xff'): return 'jpeg'
    if content[:6] in (b'GIF87a', b'GIF89a'): return 'gif'
    if content.startswith(b'RIFF') and content[8:12] == b'WEBP': return 'webp'
    raise ValueError('Images must be PNG, JPEG, GIF or WebP')


def card_name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 100:
        raise ValueError('Card and deck names must contain 1–100 characters')
    return value.strip()


def read_deck(payload):
    if not payload or len(payload) > MAX_DECK_BYTES:
        raise ValueError('Deck ZIP must be at most 256 MB')
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            infos = archive.infolist()
            if len(infos) > 1024 or sum(info.file_size for info in infos) > MAX_DECK_BYTES:
                raise ValueError('Deck archive expands beyond its allowed size or entry count')
            names = set()
            for info in infos:
                name = info.filename.rstrip('/')
                if (not name or '\\' in name or ':' in name or name.startswith('/')
                        or any(part in ('', '.', '..') for part in name.split('/'))
                        or stat.S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1):
                    raise ValueError('Deck ZIP contains an unsafe or encrypted entry')
                if info.filename in names:
                    raise ValueError('Deck ZIP contains duplicate filenames')
                names.add(info.filename)
            info = archive.getinfo('deck.json')
            if info.file_size > 1024 * 1024:
                raise ValueError('deck.json is too large')
            manifest = json.loads(archive.read(info).decode('utf-8-sig'))
            if (not isinstance(manifest, dict) or manifest.get('format') != FORMAT
                    or type(manifest.get('version')) is not int or manifest['version'] != 1):
                raise ValueError('Unsupported deck format/version')
            title = card_name(manifest.get('name', 'Custom deck'))
            rows = manifest.get('cards')
            if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_CARDS:
                raise ValueError('Deck must contain 1–500 card entries')
            result, images, count = [], {}, 0
            for row in rows:
                if not isinstance(row, dict): raise ValueError('Invalid card entry')
                name = card_name(row.get('name'))
                quantity = row.get('quantity', 1)
                if type(quantity) is not int or not 1 <= quantity <= MAX_CARDS:
                    raise ValueError('Card quantities must be positive whole numbers')
                count += quantity
                if count > MAX_CARDS: raise ValueError('A deck may contain at most 500 card copies')
                reference = row.get('image')
                if not isinstance(reference, str) or reference not in names:
                    raise ValueError('A card references a missing image inside the ZIP')
                if reference not in images:
                    info = archive.getinfo(reference)
                    if not 0 < info.file_size <= MAX_IMAGE_BYTES or info.is_dir():
                        raise ValueError('Each card image must be at most 4 MB')
                    content = archive.read(info)
                    images[reference] = (image_format(content), content)
                kind, content = images[reference]
                result.append(dict(name=name, quantity=quantity, reference=reference, kind=kind, content=content))
            return title, result
    except (zipfile.BadZipFile, KeyError, UnicodeError, json.JSONDecodeError, RuntimeError, RecursionError, NotImplementedError) as error:
        raise ValueError('Invalid deck ZIP: include a valid deck.json and its referenced images') from error


def write_deck(title, cards, root, custom_only=True):
    title = card_name(title)
    selected = [card for card in cards if not custom_only or card['imageUrl'].startswith('/images/custom/')]
    if not 1 <= len(selected) <= MAX_CARDS:
        raise ValueError('Select between 1 and 500 cards; no matching cards may be available to export')
    output, images, rows, total = io.BytesIO(), {}, [], 0
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for card in selected:
            reference = unquote(urlsplit(card['imageUrl']).path).lstrip('/')
            path = (root / reference).resolve()
            if not path.is_relative_to((root / 'images').resolve()) or not path.is_file():
                raise ValueError('A card image is missing from the host')
            if reference not in images:
                if not 0 < path.stat().st_size <= MAX_IMAGE_BYTES:
                    raise ValueError('Each card image must be at most 4 MB')
                content = path.read_bytes()
                total += len(content)
                if total > MAX_DECK_BYTES - 1024 * 1024: raise ValueError('Deck images exceed 256 MB')
                name = 'images/' + str(len(images) + 1).zfill(4) + '.' + image_format(content)
                images[reference] = name
                archive.writestr(name, content)
            entry = dict(name=card_name(card['name']), image=images[reference], quantity=1)
            if rows and all(rows[-1][key] == entry[key] for key in ('name', 'image')):
                rows[-1]['quantity'] += 1
            else: rows.append(entry)
        archive.writestr('deck.json', json.dumps(dict(format=FORMAT, version=1, name=title, cards=rows), ensure_ascii=False, indent=2))
    result = output.getvalue()
    if len(result) > MAX_DECK_BYTES: raise ValueError('Deck ZIP exceeds 256 MB')
    return result
