import http.client
import json
import random
import socket
import threading
import time
from urllib.parse import urlsplit

from django.conf import settings


class ModelUnavailable(Exception):
    """The model server could not be reached or gave no usable answer.

    retryable: worth asking again after a pause (a timeout, a refused connection, a 5xx,
    a 429). False for answers that will not change by waiting, such as 401 for a wrong
    token or 404 for a wrong address: the job fails at once instead.
    """

    def __init__(self, message, retryable=True):
        super().__init__(message)
        self.retryable = retryable


class ModelBusy(ModelUnavailable):
    """The model server is working, but is making as many cards as it can right now.

    It says so with a 503 and a Retry-After header, before doing any work. A 503 without that
    header (a proxy whose server is down, say) stays an ordinary ModelUnavailable.
    """

    def __init__(self, message, retry_after):
        super().__init__(message)
        self.retry_after = retry_after  # seconds


MAX_RETRY_AFTER_SECONDS = 10


def _seconds(retry_after):
    """The Retry-After header as seconds. It may also hold a date, which the card service never sends."""
    try:
        return min(max(int(retry_after), 0), MAX_RETRY_AFTER_SECONDS)
    except ValueError:
        return 1


# One kept-alive connection per worker thread to the model service, instead of a new TCP
# connection for every card.
_local = threading.local()


def _connection(base_url, timeout):
    parts = urlsplit(base_url)
    key = (parts.scheme, parts.hostname, parts.port, timeout)
    conn = getattr(_local, "conn", None)
    if conn is None or getattr(_local, "key", None) != key:
        if conn is not None:
            conn.close()
        cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        conn = cls(parts.hostname, parts.port, timeout=timeout)
        _local.conn, _local.key = conn, key
    return conn, parts.path.rstrip("/")


def _drop_connection():
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
    _local.conn = None


def request_cards(count, lobby_id=None):
    """Ask the model for `count` cards, each a list of ten {word, alias, hint} entries.

    If MODEL_SERVER_URL is set, each card is requested from the model service
    (POST /generate_card). Otherwise the stand-in below is used, so the backend
    still runs and tests still pass with no model server.

    `lobby_id` is the match id. The model service uses it only to avoid repeating
    words within one match; nothing else about the match is sent.
    """
    url = getattr(settings, "MODEL_SERVER_URL", "")
    if url:
        return [_request_card(url, lobby_id) for _ in range(count)]
    return _stand_in_cards(count)


def close_connections():
    """Close this thread's kept-alive connection (a worker thread that is about to end)."""
    _drop_connection()


def _post(base_url, body, headers, timeout):
    """POST /generate_card on the kept-alive connection. Returns (status, Retry-After, raw body).

    A kept-alive connection the server has meanwhile closed fails at once on reuse; that one
    case is sent again on a fresh connection and does not count as an attempt."""
    for fresh in (False, True):
        conn, prefix = _connection(base_url, timeout)
        reused = conn.sock is not None
        try:
            conn.request("POST", prefix + "/generate_card", body=body, headers=headers)
            response = conn.getresponse()
            return response.status, response.getheader("Retry-After"), response.read()
        except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError) as exc:
            _drop_connection()
            if fresh or not reused:
                raise ModelUnavailable(f"The model server could not be reached: {exc!r}") from exc
        except (socket.timeout, TimeoutError, OSError, http.client.HTTPException) as exc:
            _drop_connection()
            raise ModelUnavailable(f"The model server could not be reached: {exc!r}") from exc


def _request_card(base_url, lobby_id):
    body = json.dumps({"lobby_id": lobby_id} if lobby_id else {}).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    token = getattr(settings, "MODEL_SERVER_TOKEN", "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    timeout = getattr(settings, "MODEL_TIMEOUT_SECONDS", 30)
    status, retry_after, raw = _post(base_url, body, headers, timeout)
    if status == 503 and retry_after is not None:
        raise ModelBusy("The model server is busy with other cards.", _seconds(retry_after))
    if status != 200:
        retryable = status >= 500 or status == 429
        raise ModelUnavailable(f"The model server answered with HTTP {status}.", retryable=retryable)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ModelUnavailable("The model server did not return valid JSON.") from exc

    words = payload.get("words") if isinstance(payload, dict) else None
    if not isinstance(words, list):
        raise ModelUnavailable("The model server's answer had no list of words.")
    # Only the three fields the game uses are passed on; accept_card checks the rest.
    return [
        {"word": w.get("word"), "alias": w.get("alias"), "hint": w.get("hint")} if isinstance(w, dict) else w
        for w in words
    ]


def _stand_in_cards(count):
    delay = getattr(settings, "STAND_IN_DELAY_SECONDS", 0)
    if delay:
        time.sleep(delay)

    fail_rate = getattr(settings, "STAND_IN_FAIL_RATE", 0.0)
    if random.random() < fail_rate / 2:
        raise ModelUnavailable("The stand-in model is pretending to be down.")

    return [_make_card(fail_rate) for _ in range(count)]


def _make_card(fail_rate):
    numbers = random.sample(range(1, 100000), 10)
    card = [
        {
            "word": f"Stand-in word {n}",
            "alias": f"clue{n}",
            "hint": f"Placeholder hint for stand-in word {n}, made for testing.",
        }
        for n in numbers
    ]
    if random.random() < fail_rate / 2:
        card[random.randrange(10)]["hint"] = ""  # a broken entry, to exercise the retry rule
    return card
