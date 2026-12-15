"""Клиенты Gemini на разных ключах делят один SSL-контекст и sync httpx-клиент (экономия ~20 МБ RSS),
но ключи у них свои, а асинхронные запросы по-прежнему идут через aiohttp."""
import unittest

from google import genai

import tests  # noqa: F401 — окружение до импорта бота
import gemini_client as g


class SharedTransportTest(unittest.TestCase):
    def setUp(self):
        self.a = genai.Client(api_key="key-a", http_options=g._http_options)._api_client
        self.b = genai.Client(api_key="key-b", http_options=g._http_options)._api_client

    def test_module_clients_use_shared_options(self):
        shared = g._http_options.httpx_client
        for client in g._clients:
            self.assertIs(client._api_client._httpx_client, shared)

    def test_ssl_context_and_sync_client_shared(self):
        ctx = g._http_options.client_args["verify"]
        self.assertIs(self.a._httpx_client, self.b._httpx_client)
        self.assertIs(self.a._async_client_session_request_args["ssl"], ctx)
        self.assertIs(self.b._async_client_session_request_args["ssl"], ctx)
        self.assertIs(self.a._websocket_ssl_ctx["ssl"], ctx)
        self.assertIs(self.b._websocket_ssl_ctx["ssl"], ctx)
        # Лишний для aiohttp ключ 'verify' genai отфильтровывает.
        self.assertNotIn("verify", self.a._async_client_session_request_args)

    def test_aiohttp_path_kept(self):
        self.assertTrue(self.a._use_aiohttp())
        self.assertTrue(self.b._use_aiohttp())

    def test_keys_stay_per_client(self):
        self.assertEqual(self.a._http_options.headers["x-goog-api-key"], "key-a")
        self.assertEqual(self.b._http_options.headers["x-goog-api-key"], "key-b")
        # Общий объект опций ключом не испачкан.
        self.assertNotIn("x-goog-api-key", g._http_options.headers or {})

    def test_close_keeps_shared_client_open(self):
        genai.Client(api_key="key-c", http_options=g._http_options).close()
        self.assertFalse(g._http_options.httpx_client.is_closed)


if __name__ == "__main__":
    unittest.main()
