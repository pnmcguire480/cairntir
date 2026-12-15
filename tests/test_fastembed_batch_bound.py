"""Long inputs must not force neighboring texts into a large padded model batch."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from cairntir.memory.embeddings import FastEmbedProvider


class RecordingModel:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def embed(self, texts: list[str]) -> Iterator[list[float]]:
        self.calls.append(list(texts))
        if len(texts) > 1 and any(len(text) == 6000 for text in texts):
            raise MemoryError("oversized padded batch")
        for text in texts:
            yield [float(len(text)), float(ord(text[-1]))]


@pytest.mark.usefixtures("tmp_cairntir_home")
def test_fastembed_isolates_long_inputs_and_retains_order_and_duplicates() -> None:
    provider = FastEmbedProvider()
    model = RecordingModel()
    provider._model = model
    provider._dim = 2
    inputs = ["first", "second", "a" * 6000, "b" * 6000, "second", "a" * 6000, "end"]
    rows = provider.embed(tuple(inputs))
    assert [text for batch in model.calls for text in batch] == inputs
    assert rows == [[float(len(text)), float(ord(text[-1]))] for text in inputs]
