"""Local HTTP client for the Java/JDBC service; no SQL is executed in Python."""
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class DatabaseUnavailable(RuntimeError):
    pass


class DatabaseClient:
    def __init__(self, url='http://127.0.0.1:8081'):
        self.url = url.rstrip('/')

    def health(self):
        try:
            with urlopen(self.url + '/health', timeout=5) as response:
                if json.load(response).get('service') != 'tabletop-java-database':
                    raise DatabaseUnavailable('The database URL is not the Java tabletop service')
        except (URLError, TimeoutError, OSError, ValueError) as error:
            raise DatabaseUnavailable('Start the Java database service first (see README.md)') from error

    def call(self, session, room, action, **fields):
        payload = json.dumps(dict(session=session, room=room, action=action, **fields)).encode()
        # Saving an absolute layout is idempotent, so a lost response can be retried safely.
        for attempt in range(2):
            try:
                request = Request(self.url + '/room', data=payload, headers={'Content-Type': 'application/json'})
                with urlopen(request, timeout=10) as response:
                    return json.load(response)
            except HTTPError as error:
                if error.code == 400:
                    raise ValueError(json.loads(error.read()).get('error', 'Database rejected this action')) from error
                raise DatabaseUnavailable('Java database request failed; check the Java terminal') from error
            except (URLError, TimeoutError, OSError, ValueError) as error:
                if attempt:
                    raise DatabaseUnavailable('Cannot reach the Java database service; restart it and retry') from error
