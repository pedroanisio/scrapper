"""Ollama embedding client: a wrong vector is worse than no vector.

The client is the boundary between this system and a model server it does not
control. Its contract is narrow and its failure behaviour matters more than its
happy path: a batch that silently returns fewer vectors than inputs would
mis-assign every embedding after the gap, filing passages under the wrong text
with nothing downstream able to detect it.

Everything here runs against a fake transport. The live model is exercised
separately; these tests pin the contract, not the model.
"""

import json
from typing import Any

import pytest

from src.services.embeddings import (
    EMBEDDING_DIMENSIONS,
    EmbeddingError,
    OllamaEmbedder,
)


class FakeResponse:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self._payload = payload
        self.status = status

    def read(self) -> bytes:
        return json.dumps(self._payload).encode()

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _vector(seed: float = 0.1) -> list[float]:
    return [seed] * EMBEDDING_DIMENSIONS


def _transport(payload: dict[str, Any]) -> Any:
    def send(_url: str, _body: bytes, _timeout: float) -> FakeResponse:
        return FakeResponse(payload)

    return send


class TestEmbedBatch:
    def test_a_batch_returns_one_vector_per_input(self) -> None:
        embedder = OllamaEmbedder(
            base_url="http://ollama:11434",
            model="nomic-embed-text",
            transport=_transport({"embeddings": [_vector(0.1), _vector(0.2)]}),
        )

        vectors = embedder.embed(["first", "second"])

        assert len(vectors) == 2
        assert all(len(vector) == EMBEDDING_DIMENSIONS for vector in vectors)

    def test_an_empty_batch_never_calls_the_model(self) -> None:
        calls: list[str] = []

        def send(url: str, _body: bytes, _timeout: float) -> FakeResponse:
            calls.append(url)
            return FakeResponse({"embeddings": []})

        embedder = OllamaEmbedder(base_url="http://ollama:11434", model="m", transport=send)

        assert embedder.embed([]) == []
        assert calls == []

    def test_the_request_names_the_configured_model(self) -> None:
        seen: dict[str, Any] = {}

        def send(url: str, body: bytes, _timeout: float) -> FakeResponse:
            seen["url"] = url
            seen["body"] = json.loads(body)
            return FakeResponse({"embeddings": [_vector()]})

        embedder = OllamaEmbedder(base_url="http://ollama:11434/", model="bge-m3", transport=send)
        embedder.embed(["text"])

        assert seen["url"] == "http://ollama:11434/api/embed"
        assert seen["body"]["model"] == "bge-m3"
        assert seen["body"]["input"] == ["text"]


class TestContractViolations:
    """The model server is untrusted input, exactly like a scraped page."""

    def test_a_short_batch_is_refused_rather_than_misaligned(self) -> None:
        embedder = OllamaEmbedder(
            base_url="http://x", model="m", transport=_transport({"embeddings": [_vector()]})
        )

        # Two inputs, one vector: accepting this would attach the first text's
        # embedding to the second passage from here on.
        with pytest.raises(EmbeddingError, match="expected 2"):
            embedder.embed(["first", "second"])

    def test_a_wrong_dimension_is_refused(self) -> None:
        embedder = OllamaEmbedder(
            base_url="http://x", model="m", transport=_transport({"embeddings": [[0.1, 0.2]]})
        )

        # The column is vector(768); a 2-dim row would fail at insert time, far
        # from the cause. Failing here names the model instead.
        with pytest.raises(EmbeddingError, match="dimension"):
            embedder.embed(["text"])

    def test_a_response_without_embeddings_is_refused(self) -> None:
        embedder = OllamaEmbedder(
            base_url="http://x", model="m", transport=_transport({"error": "model not found"})
        )

        with pytest.raises(EmbeddingError):
            embedder.embed(["text"])

    def test_malformed_json_is_refused(self) -> None:
        class Broken:
            status = 200

            def read(self) -> bytes:
                return b"not json"

            def __enter__(self) -> "Broken":
                return self

            def __exit__(self, *_args: object) -> None:
                return None

        embedder = OllamaEmbedder(base_url="http://x", model="m", transport=lambda *_a: Broken())

        with pytest.raises(EmbeddingError):
            embedder.embed(["text"])

    def test_a_transport_failure_is_wrapped_not_leaked(self) -> None:
        def explode(*_args: object) -> FakeResponse:
            raise OSError("connection refused")

        embedder = OllamaEmbedder(base_url="http://x", model="m", transport=explode)

        # A caller should handle one error type, not urllib's whole hierarchy.
        with pytest.raises(EmbeddingError, match="connection refused"):
            embedder.embed(["text"])

    def test_a_singular_embedding_field_is_accepted(self) -> None:
        """Older Ollama builds answer ``embedding`` for a single input."""
        embedder = OllamaEmbedder(
            base_url="http://x", model="m", transport=_transport({"embedding": _vector()})
        )

        assert len(embedder.embed(["text"])) == 1


class TestBatching:
    def test_a_large_input_list_is_split_into_bounded_requests(self) -> None:
        batches: list[int] = []

        def send(_url: str, body: bytes, _timeout: float) -> FakeResponse:
            inputs = json.loads(body)["input"]
            batches.append(len(inputs))
            return FakeResponse({"embeddings": [_vector() for _ in inputs]})

        embedder = OllamaEmbedder(base_url="http://x", model="m", transport=send, batch_size=4)

        vectors = embedder.embed([f"text {index}" for index in range(10)])

        assert len(vectors) == 10
        assert batches == [4, 4, 2]
        assert max(batches) <= 4

    def test_vectors_stay_in_input_order_across_batches(self) -> None:
        def send(_url: str, body: bytes, _timeout: float) -> FakeResponse:
            inputs = json.loads(body)["input"]
            # Encode the input's identity into its vector so order is checkable.
            return FakeResponse(
                {
                    "embeddings": [
                        [float(text.split()[-1])] * EMBEDDING_DIMENSIONS for text in inputs
                    ]
                }
            )

        embedder = OllamaEmbedder(base_url="http://x", model="m", transport=send, batch_size=3)

        vectors = embedder.embed([f"text {index}" for index in range(7)])

        assert [vector[0] for vector in vectors] == [float(index) for index in range(7)]


class TestHealth:
    def test_availability_is_reported_not_raised(self) -> None:
        def explode(*_args: object) -> FakeResponse:
            raise OSError("down")

        embedder = OllamaEmbedder(base_url="http://x", model="m", transport=explode)

        # The worker uses this to decide whether to start, so it must answer
        # rather than throw.
        assert embedder.is_available() is False

    def test_a_reachable_server_reports_available(self) -> None:
        embedder = OllamaEmbedder(
            base_url="http://x", model="m", transport=_transport({"embeddings": [_vector()]})
        )

        assert embedder.is_available() is True
