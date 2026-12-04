import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from local_ollama import LocalModelError, OllamaClient, _model_lock, loopback_url
import time

SCHEMA = {"type": "object", "properties": {
    "text": {"type": "string"}, "ok": {"type": "boolean"}},
    "required": ["text", "ok"]}


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class LocalOllamaTests(unittest.TestCase):
    def test_loopback_only(self):
        self.assertEqual(loopback_url("http://127.0.0.1:11434/"), "http://127.0.0.1:11434")
        for url in ("https://127.0.0.1:11434", "http://192.168.1.2:11434", "http://localhost:11434/path"):
            with self.assertRaises(ValueError):
                loopback_url(url)

    def test_mlx_image_omits_format_and_disables_thinking(self):
        def reply(request, timeout):
            sent = json.loads(request.data)
            self.assertNotIn("format", sent)
            self.assertIs(sent["think"], False)
            self.assertEqual(sent["messages"][0]["images"], ["YWJj"])
            return Response(json.dumps({"message": {"content": '```json\n{"text":"read","ok":true}\n```'}}).encode())
        with patch("local_ollama.urllib.request.urlopen", side_effect=reply):
            self.assertEqual(OllamaClient().ask(model="gemma4:12b-mlx", prompt="read", schema=SCHEMA,
                                                 images=[b"abc"])["text"], "read")

    def test_501_fallback_for_other_runner(self):
        requests = []
        def reply(request, timeout):
            sent = json.loads(request.data); requests.append(sent)
            if len(requests) == 1:
                raise urllib.error.HTTPError(request.full_url, 501, "Not Implemented", {},
                                             io.BytesIO(b'{"error":"structured output is unavailable"}'))
            return Response(b'{"message":{"content":"{\\"text\\":\\"ok\\",\\"ok\\":true}"}}')
        with patch("local_ollama.urllib.request.urlopen", side_effect=reply):
            self.assertEqual(OllamaClient().ask(model="other", prompt="read", schema=SCHEMA)["text"], "ok")
        self.assertIn("format", requests[0]); self.assertNotIn("format", requests[1])

    def test_schema_rejects_hallucinated_wrong_type(self):
        with patch("local_ollama.urllib.request.urlopen", return_value=Response(
                b'{"message":{"content":"{\\"text\\":12,\\"ok\\":true}"}}')):
            with self.assertRaises(LocalModelError):
                OllamaClient().ask(model="other", prompt="read", schema=SCHEMA)

    def test_bounded_lock_wait_prevents_second_inference(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "model.lock"
            with _model_lock(lock, time.monotonic() + 1):
                with patch("local_ollama.urllib.request.urlopen") as urlopen:
                    with self.assertRaises(TimeoutError):
                        OllamaClient(lock_path=lock).ask(model="other", prompt="read", schema=SCHEMA,
                                                         timeout_s=0.03)
                    urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
