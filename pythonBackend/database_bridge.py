"""Local HTTP client for the Java/JDBC service; no SQL is executed in Python."""
import json
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class DatabaseUnavailable(RuntimeError):
    pass


class TableRequestError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class DatabaseClient:
    def __init__(self, url='http://127.0.0.1:8081'):
        self.url = url.rstrip('/')

    def health(self):
        try:
            with urlopen(self.url + '/health', timeout=5) as response:
                health = json.load(response)
                if health.get('service') != 'tabletop-java-database' or health.get('version', 0) < 2:
                    raise DatabaseUnavailable('The database URL is not the Java tabletop service')
        except (URLError, TimeoutError, OSError, ValueError) as error:
            raise DatabaseUnavailable('Start the Java database service first (see README.md)') from error

    def call(self, session, room, action, **fields):
        fields.setdefault('requestId', uuid.uuid4().hex)
        payload = json.dumps(dict(session=session, room=room, action=action, **fields)).encode()
        # Reuse the request ID on retry; Java deduplicates successful mutations.
        for attempt in range(2):
            try:
                request = Request(self.url + '/room', data=payload, headers={'Content-Type': 'application/json'})
                with urlopen(request, timeout=10) as response:
                    return json.load(response)
            except HTTPError as error:
                if error.code in (400, 401, 403, 409):
                    raise TableRequestError(error.code, json.loads(error.read()).get('error', 'Java rejected this action')) from error
                raise DatabaseUnavailable('Java database request failed; check the Java terminal') from error
            except (URLError, TimeoutError, OSError, ValueError) as error:
                if attempt:
                    raise DatabaseUnavailable('Cannot reach the Java database service; restart it and retry') from error
