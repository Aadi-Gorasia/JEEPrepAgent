"""Bounded, loopback-only Ollama client for local JEE model roles.

Ollama's MLX runner can accept images while rejecting structured ``format``
requests with HTTP 501. Text/GGUF models may still use constrained output.
Every response is parsed and checked locally; model assertions are not facts.
"""

from __future__ import annotations

import base64
import fcntl
import ipaddress
import json
import os
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
from contextlib import contextmanager
from pathlib import Path

MAX_IMAGE_BYTES = 8_000_000
MAX_RESPONSE_BYTES = 2_000_000


@contextmanager
def _model_lock(path: Path, deadline: float):
    """Serialize Ollama calls across launchd jobs on memory-limited Macs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for local model lock")
                time.sleep(min(0.2, max(0.01, deadline - time.monotonic())))
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        os.close(handle)


class LocalModelError(RuntimeError):
    pass


def loopback_url(url: str) -> str:
    parsed = urlparse(url)
    if (parsed.scheme != "http" or parsed.username or parsed.password or
            parsed.path not in ("", "/") or parsed.query or parsed.fragment or not parsed.port):
        raise ValueError("Ollama must use a plain loopback HTTP URL with an explicit port")
    try:
        if not ipaddress.ip_address(parsed.hostname or "").is_loopback:
            raise ValueError("Ollama endpoint must be loopback")
    except ValueError:
        if parsed.hostname != "localhost":
            raise ValueError("Ollama endpoint must be loopback") from None
    return url.rstrip("/")


def _json_object(text: str) -> dict:
    """Accept plain or fenced JSON, including an explanatory preamble."""
    for start, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, end = json.JSONDecoder().raw_decode(text[start:])
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    raise LocalModelError("Local model did not return a JSON object")


def _validate(value: object, schema: dict, location: str = "answer") -> None:
    kind = schema.get("type")
    types = {"object": dict, "array": list, "string": str,
             "boolean": bool, "integer": int, "number": (int, float)}
    if kind in types:
        if not isinstance(value, types[kind]) or (kind in ("number", "integer") and isinstance(value, bool)):
            raise LocalModelError(f"{location} must be {kind}")
    if "enum" in schema and value not in schema["enum"]:
        raise LocalModelError(f"{location} has an unsupported value")
    if kind == "object":
        for key in schema.get("required", []):
            if key not in value:
                raise LocalModelError(f"{location}.{key} is missing")
        for key, spec in schema.get("properties", {}).items():
            if key in value:
                _validate(value[key], spec, f"{location}.{key}")
    elif kind == "array":
        for index, entry in enumerate(value):
            _validate(entry, schema.get("items", {}), f"{location}[{index}]")


class OllamaClient:
    """Use local models serially, with a bounded call and schema validation."""

    def __init__(self, base_url: str = "http://127.0.0.1:11434", *,
                 mlx_models: tuple[str, ...] = ("gemma4:12b-mlx",),
                 lock_path: Path | None = None) -> None:
        self.base_url = loopback_url(base_url)
        self.mlx_models = set(mlx_models)
        self.lock_path = lock_path or Path(tempfile.gettempdir()) / f"jeeprepagent-ollama-{os.getuid()}.lock"

    def ask(self, *, model: str, prompt: str, schema: dict,
            images: list[bytes] | None = None, timeout_s: float = 240,
            max_predict: int = 800) -> dict:
        if not model or timeout_s <= 0 or max_predict < 1 or max_predict > 4096:
            raise ValueError("Invalid model, timeout, or generation budget")
        images = images or []
        if any(not img or len(img) > MAX_IMAGE_BYTES for img in images):
            raise ValueError("Image is empty or exceeds 8 MB")
        deadline = time.monotonic() + timeout_s
        # The MLX runner advertises vision but returns 501 for schema format.
        constrained = model not in self.mlx_models
        for attempt in range(2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Local model time budget exhausted")
            message = {"role": "user", "content": prompt +
                       "\nReturn exactly one JSON object with these fields and types: " +
                       json.dumps(schema, separators=(",", ":"))}
            if images:
                message["images"] = [base64.b64encode(img).decode("ascii") for img in images]
            payload = {"model": model, "stream": True, "think": False,
                       "options": {"temperature": 0, "num_predict": max_predict, "num_ctx": 8192},
                       "messages": [message]}
            if constrained:
                payload["format"] = schema
            request = urllib.request.Request(self.base_url + "/api/chat",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            try:
                with _model_lock(self.lock_path, deadline):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Local model time budget exhausted")
                    with urllib.request.urlopen(request, timeout=remaining) as response:
                        # Ollama's non-streaming response can keep a socket read
                        # alive far beyond the intended timeout while the model
                        # generates. Read NDJSON chunks and shrink the socket
                        # timeout against one monotonic deadline on every line.
                        chunks = []
                        total = 0
                        sock = response.fp.raw._sock
                        while True:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError("Local model response exceeded its wall-clock budget")
                            sock.settimeout(remaining)
                            line = response.readline(MAX_RESPONSE_BYTES - total + 1)
                            if not line:
                                break
                            total += len(line)
                            if total > MAX_RESPONSE_BYTES:
                                raise LocalModelError("Ollama response exceeded 2 MB")
                            try:
                                event = json.loads(line)
                            except (ValueError, TypeError) as exc:
                                raise LocalModelError("Ollama returned an invalid streaming response") from exc
                            if event.get("error"):
                                raise LocalModelError(f"Ollama stream error: {str(event['error'])[:250]}")
                            content = event.get("message", {}).get("content", "")
                            if content:
                                chunks.append(content)
                            if event.get("done"):
                                break
                        raw = "".join(chunks).encode("utf-8")
            except urllib.error.HTTPError as exc:
                try:
                    detail = exc.read(1024).decode("utf-8", "replace")
                finally:
                    exc.close()
                if attempt == 0 and constrained and exc.code == 501 and "structured output is unavailable" in detail:
                    constrained = False
                    continue
                raise LocalModelError(f"Ollama HTTP {exc.code}: {detail[:250]}") from exc
            except TimeoutError:
                raise
            except OSError as exc:
                raise LocalModelError(f"Local Ollama request failed: {type(exc).__name__}: {exc}") from exc
            if len(raw) > MAX_RESPONSE_BYTES:
                raise LocalModelError("Ollama response exceeded 2 MB")
            try:
                answer = _json_object(raw.decode("utf-8"))
                _validate(answer, schema)
                return answer
            except (ValueError, KeyError, TypeError) as exc:
                raise LocalModelError("Ollama returned an invalid response envelope") from exc
        raise LocalModelError("Local Ollama model rejected structured output")


def tiny_vision_test(client: OllamaClient, model: str = "gemma4:12b-mlx") -> dict:
    """Real local image path test; run explicitly, not on each daily tick."""
    import pymupdf

    document = pymupdf.open()
    page = document.new_page(width=300, height=100)
    page.insert_text((30, 60), "VISION-CHECK 314", fontsize=20)
    image = page.get_pixmap().tobytes("png")
    document.close()
    started = time.monotonic()
    answer = client.ask(model=model, prompt="Read the exact text in the image.",
        images=[image], schema={"type": "object", "properties": {"text": {"type": "string"}},
                                "required": ["text"]}, timeout_s=240, max_predict=100)
    return {"ready": "VISION-CHECK 314" in answer["text"].upper(),
            "elapsed_s": round(time.monotonic() - started, 1), "observed": answer["text"]}
