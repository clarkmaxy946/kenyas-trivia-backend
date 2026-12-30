import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from django.test import SimpleTestCase, override_settings

from .model_client import ModelBusy, ModelUnavailable, request_cards

HINT = "A short hint that is long enough to pass."
CARD = {"words": [{"word": f"Word {i}", "alias": f"clue{i}", "hint": HINT, "extra": 1} for i in range(10)]}


def serve(status=200, body=None, delay=0, headers=None):
    seen = []
    auth = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            seen.append((self.path, json.loads(self.rfile.read(length) or b"{}")))
            auth.append(self.headers.get("Authorization"))
            if delay:
                import time

                time.sleep(delay)
            data = body if isinstance(body, bytes) else json.dumps(CARD if body is None else body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            try:
                self.wfile.write(data)
            except OSError:
                pass  # the client already gave up (the timeout test); nothing to report

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.auth = auth
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen, f"http://127.0.0.1:{server.server_port}"


class ModelClientTests(SimpleTestCase):
    def call(self, url, **kw):
        with override_settings(
            MODEL_SERVER_URL=url,
            MODEL_TIMEOUT_SECONDS=kw.pop("timeout", 5),
            MODEL_SERVER_TOKEN=kw.pop("token", ""),
        ):
            return request_cards(kw.pop("count", 1), **kw)

    def test_stand_in_is_used_when_no_server_is_configured(self):
        with override_settings(MODEL_SERVER_URL="", STAND_IN_DELAY_SECONDS=0, STAND_IN_FAIL_RATE=0.0):
            cards = request_cards(2)
        self.assertEqual(len(cards), 2)
        self.assertEqual(len(cards[0]), 10)

    def test_a_card_is_requested_per_call_with_the_lobby_id(self):
        server, seen, url = serve()
        self.addCleanup(server.server_close)  # cleanups run last-first: shut down, then close
        self.addCleanup(server.shutdown)
        cards = self.call(url, count=2, lobby_id="match-1")
        self.assertEqual(len(cards), 2)
        self.assertEqual(seen, [("/generate_card", {"lobby_id": "match-1"})] * 2)

    def test_only_word_alias_and_hint_are_passed_on(self):
        server, _, url = serve()
        self.addCleanup(server.server_close)  # cleanups run last-first: shut down, then close
        self.addCleanup(server.shutdown)
        card = self.call(url)[0]
        self.assertEqual(set(card[0]), {"word", "alias", "hint"})

    def test_no_lobby_id_sends_an_empty_body(self):
        server, seen, url = serve()
        self.addCleanup(server.server_close)  # cleanups run last-first: shut down, then close
        self.addCleanup(server.shutdown)
        self.call(url)
        self.assertEqual(seen[0][1], {})

    def test_server_error_becomes_model_unavailable(self):
        server, _, url = serve(status=500, body={"detail": "boom"})
        self.addCleanup(server.server_close)  # cleanups run last-first: shut down, then close
        self.addCleanup(server.shutdown)
        with self.assertRaises(ModelUnavailable):
            self.call(url)

    def test_only_a_503_that_says_when_to_come_back_is_busy(self):
        for headers, wait in (({"Retry-After": "1"}, 1), ({"Retry-After": "600"}, 10), ({"Retry-After": "soon"}, 1)):
            server, _, url = serve(status=503, body={"detail": "Busy."}, headers=headers)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            with self.subTest(headers=headers), self.assertRaises(ModelBusy) as caught:
                self.call(url)
            self.assertEqual(caught.exception.retry_after, wait)

        server, _, url = serve(status=503, body={"detail": "x"})  # a proxy whose server is down
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with self.assertRaises(ModelUnavailable) as caught:
            self.call(url)
        self.assertNotIsInstance(caught.exception, ModelBusy)

    def test_invalid_json_becomes_model_unavailable(self):
        server, _, url = serve(body=b"not json")
        self.addCleanup(server.server_close)  # cleanups run last-first: shut down, then close
        self.addCleanup(server.shutdown)
        with self.assertRaises(ModelUnavailable):
            self.call(url)

    def test_missing_words_becomes_model_unavailable(self):
        server, _, url = serve(body={"cards": []})
        self.addCleanup(server.server_close)  # cleanups run last-first: shut down, then close
        self.addCleanup(server.shutdown)
        with self.assertRaises(ModelUnavailable):
            self.call(url)

    def test_slow_server_times_out(self):
        server, _, url = serve(delay=2)
        self.addCleanup(server.server_close)  # cleanups run last-first: shut down, then close
        self.addCleanup(server.shutdown)
        with self.assertRaises(ModelUnavailable):
            self.call(url, timeout=0.3)

    def test_unreachable_server_becomes_model_unavailable(self):
        with self.assertRaises(ModelUnavailable):
            self.call("http://127.0.0.1:9")

    def test_the_shared_token_is_sent_when_configured(self):
        server, _, url = serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.call(url, token="s3cret")
        self.call(url)
        self.assertEqual(server.auth, ["Bearer s3cret", None])


class KeepAliveTests(SimpleTestCase):
    def test_one_connection_carries_many_cards(self):
        clients = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"  # keep the connection open between requests

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                clients.append(self.client_address)
                data = json.dumps(CARD).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        from http.server import ThreadingHTTPServer

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with override_settings(MODEL_SERVER_URL=f"http://127.0.0.1:{server.server_port}", MODEL_TIMEOUT_SECONDS=5):
            self.assertEqual(len(request_cards(4)), 4)
        self.assertEqual(len(clients), 4)
        self.assertEqual(len(set(clients)), 1)  # every card came over the same TCP connection

    def test_a_wrong_token_is_not_worth_retrying_but_a_busy_service_is(self):
        for status, retryable in ((401, False), (404, False), (503, True), (500, True), (429, True)):
            server, _, url = serve(status=status, body={"detail": "x"})
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            with self.subTest(status=status), override_settings(MODEL_SERVER_URL=url, MODEL_TIMEOUT_SECONDS=5):
                with self.assertRaises(ModelUnavailable) as caught:
                    request_cards(1)
                self.assertEqual(caught.exception.retryable, retryable)
