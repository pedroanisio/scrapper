"""Embed passages through a local Ollama server.

Ollama is used rather than a hosted API to keep the credential-free posture the
capture service was built around: no API key travels with a deployment, and no
captured page content leaves the host.

The client treats the model server as untrusted input, exactly as the capture
pipeline treats a scraped page. That is not defensiveness for its own sake —
if a batch returns fewer vectors than it was given, accepting it would attach
every subsequent embedding to the wrong passage, and nothing downstream could
detect the misalignment. A refused batch is recoverable; a silently misaligned
index is not.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any

logger = logging.getLogger(__name__)

#: Output width of ``nomic-embed-text``, verified against the running server
#: rather than taken from documentation. This is baked into the ``vector(768)``
#: column, so changing the model to one with a different width is a migration
#: plus a full re-embed, not a configuration change.
EMBEDDING_DIMENSIONS = 768

#: Inputs per request. Ollama embeds a batch in one forward pass, so larger
#: batches amortize the round trip; bounded because the whole batch is held in
#: memory on both sides.
DEFAULT_BATCH_SIZE = 32

type Transport = Callable[[str, bytes, float], Any]


class EmbeddingError(RuntimeError):
    """The embedding backend failed or answered something unusable."""


def _urllib_transport(url: str, body: bytes, timeout: float) -> Any:
    request = urllib.request.Request(  # noqa: S310 - fixed http(s) endpoint from settings
        url, data=body, headers={"Content-Type": "application/json"}
    )
    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310


class OllamaEmbedder:
    """Turn text into vectors using an Ollama ``/api/embed`` endpoint."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        transport: Transport = _urllib_transport,
        timeout: float = 120.0,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.transport = transport
        self.timeout = timeout
        self.batch_size = max(1, batch_size)

    @property
    def endpoint(self) -> str:
        """Full URL of the embedding endpoint."""
        return f"{self.base_url}/api/embed"

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Return one vector per input, in input order.

        Raises :class:`EmbeddingError` rather than returning a short or
        wrong-width result: a caller cannot repair a misaligned batch, because
        by then the association between text and vector is already lost.
        """
        if not texts:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            window = list(texts[start : start + self.batch_size])
            vectors.extend(self._embed_batch(window))
        return vectors

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        body = json.dumps({"model": self.model, "input": texts}).encode()
        try:
            with self.transport(self.endpoint, body, self.timeout) as response:
                raw = response.read()
        except EmbeddingError:
            raise
        except Exception as exc:
            raise EmbeddingError(f"Embedding request failed: {exc}") from exc

        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise EmbeddingError("Embedding backend returned malformed JSON") from exc
        if not isinstance(payload, dict):
            raise EmbeddingError("Embedding backend returned a non-object response")

        raw_vectors = payload.get("embeddings")
        if raw_vectors is None and "embedding" in payload:
            # Older Ollama builds answer a single input with a scalar field.
            raw_vectors = [payload["embedding"]]
        if not isinstance(raw_vectors, list):
            detail = str(payload.get("error", "no embeddings field"))
            raise EmbeddingError(f"Embedding backend returned no vectors: {detail}")
        if len(raw_vectors) != len(texts):
            raise EmbeddingError(
                f"Embedding backend returned {len(raw_vectors)} vector(s), expected {len(texts)}"
            )

        vectors: list[list[float]] = []
        for vector in raw_vectors:
            if not isinstance(vector, list) or len(vector) != EMBEDDING_DIMENSIONS:
                width = len(vector) if isinstance(vector, list) else "non-list"
                raise EmbeddingError(
                    f"Embedding backend returned dimension {width}, expected {EMBEDDING_DIMENSIONS}"
                )
            vectors.append([float(value) for value in vector])
        return vectors

    def is_available(self) -> bool:
        """Report whether the backend answers, without raising.

        The worker calls this at startup to decide whether to consume, so it
        answers a question rather than propagating a failure.
        """
        try:
            self.embed(["ping"])
        except Exception:
            logger.info("Embedding backend at %s is not available", self.base_url)
            return False
        return True
