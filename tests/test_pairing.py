import http.client
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from receiver import ATTEMPTS_PER_SOURCE, ATTEMPTS_TOTAL, ATTEMPT_WINDOW, PAIRING_SECONDS
from receiver import Handler, Pairing, Server


class PairingTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        with patch('receiver.secrets.randbelow', return_value=123):
            self.pairing = Pairing(lambda: self.now)
        self.assertEqual(self.pairing.code, '000123')

    def test_code_expires_at_ten_minutes(self):
        self.now = PAIRING_SECONDS
        self.assertEqual(self.pairing.exchange('phone', 'Bearer 000123'), 401)

    def test_one_success_even_with_concurrent_requests(self):
        start = threading.Barrier(3)
        outcomes = []

        def attempt(source):
            start.wait()
            outcomes.append(self.pairing.exchange(source, 'Bearer 000123'))

        threads = [threading.Thread(target=attempt, args=(source,)) for source in ('one', 'two')]
        for thread in threads:
            thread.start()
        start.wait()
        for thread in threads:
            thread.join()
        self.assertCountEqual(outcomes, [200, 401])

    def test_per_source_limit_resets(self):
        for _ in range(ATTEMPTS_PER_SOURCE):
            self.assertEqual(self.pairing.exchange('phone', 'Bearer 111111'), 401)
        self.assertEqual(self.pairing.exchange('phone', 'Bearer 000123'), 429)
        self.assertEqual(self.pairing.exchange('other', 'Bearer 111111'), 401)
        self.now = ATTEMPT_WINDOW
        self.assertEqual(self.pairing.exchange('phone', 'Bearer 000123'), 200)

    def test_global_limit_bounds_memory_across_source_addresses(self):
        for source in range(ATTEMPTS_TOTAL + 20):
            expected = 401 if source < ATTEMPTS_TOTAL else 429
            self.assertEqual(self.pairing.exchange(str(source), 'Bearer 111111'), expected)
        self.assertEqual(len(self.pairing.failures), ATTEMPTS_TOTAL)
        self.now = ATTEMPT_WINDOW
        self.assertEqual(self.pairing.exchange('phone', 'Bearer 000123'), 200)

    def test_http_pairing_and_legacy_bearer(self):
        with Server(('127.0.0.1', 0), Handler) as server:
            server.pairing = self.pairing
            server.token = 'existing-secret'
            # Requests use one connection each, just like Wire.java.
            def request(path, credential, body=b''):
                thread = threading.Thread(target=server.handle_request)
                thread.start()
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                try:
                    conn.request('POST', path, body, {'Authorization': 'Bearer ' + credential})
                    response = conn.getresponse()
                    return response.status, response.read(), response.getheader('Content-Type')
                finally:
                    conn.close()
                    thread.join()

            self.assertEqual(request('/pair', '000123', b'unexpected')[0], 400)
            self.assertEqual(request('/pair', 'existing-secret')[0], 401)
            self.assertEqual(request('/pair', '000123'), (200, b'existing-secret', 'text/plain'))
            self.assertEqual(request('/pair', '000123')[0], 401)
            self.assertEqual(request('/camera/wrong-route', 'existing-secret')[0], 404)
            self.assertEqual(request('/camera/wrong-route', '000123')[0], 401)
