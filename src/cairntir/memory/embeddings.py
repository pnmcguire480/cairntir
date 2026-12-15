"""Embedding providers.

Cairntir embeds drawer content into a fixed-dimension float32 vector for
semantic search via ``sqlite-vec``. This module defines a minimal
:class:`EmbeddingProvider` protocol plus three concrete implementations:

* :class:`FastEmbedProvider` — the production default. Lazy-loads
  :data:`PRODUCTION_MODEL` at :data:`PRODUCTION_DIMENSION`, served via ONNX
  Runtime instead of PyTorch so cold start drops from ~2 minutes to ~5
  seconds on CPU-only machines.
* :class:`SentenceTransformerProvider` — legacy embedder kept for opt-in
  fallback. It embeds with ``all-MiniLM-L6-v2`` at 384 dimensions, so it is
  **not** interchangeable with the default: the two write incompatible
  vector spaces and switching between them requires a full reindex. Until
  1.7.0 this file claimed they shared a model and dimension, which stopped
  being true on 2026-08-10.
* :class:`HashEmbeddingProvider` — a deterministic, dependency-free fallback
  used by the unit tests so they never touch the network or load a 90 MB
  model on every CI run.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import math
import os
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from cairntir.errors import EmbeddingError
from cairntir.memory.artifacts import MissingArtifactsError, PinnedArtifacts


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Protocol implemented by every embedding backend."""

    @property
    def dimension(self) -> int:
        """Return the embedding dimension."""
        ...

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed a batch of texts. Must return one vector per input, length == dimension."""
        ...


class HashEmbeddingProvider:
    """Deterministic hash-based embedder for tests and offline dev.

    Not semantically meaningful. Same input always maps to the same vector,
    which is all the store tests need to verify round-tripping.
    """

    def __init__(self, dimension: int = 64) -> None:
        """Create a hash embedder with the given output dimension."""
        if dimension <= 0:
            raise EmbeddingError(f"dimension must be positive, got {dimension}")
        self._dim = dimension

    @property
    def dimension(self) -> int:
        """Return the configured dimension."""
        return self._dim

    @property
    def embedding_space_id(self) -> str:
        """Return the stable identity of this non-semantic vector space."""
        return f"cairntir/hash-sha256-cyclic-v1/dimension={self._dim}"

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed each text as a unit-norm vector derived from its SHA-256 digest."""
        out: list[list[float]] = []
        for text in texts:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            # Expand digest to dimension by cycling bytes.
            raw = [digest[i % len(digest)] for i in range(self._dim)]
            # Center around zero and normalize.
            centered = [(b - 127.5) / 127.5 for b in raw]
            norm = math.sqrt(sum(x * x for x in centered)) or 1.0
            out.append([x / norm for x in centered])
        return out


PRODUCTION_MODEL = "jinaai/jina-embeddings-v2-small-en"
"""The production embedding model.

Replaced ``all-MiniLM-L6-v2`` on 2026-08-10 because MiniLM's configured
truncation is **128 tokens** — roughly 500 characters — which made 73.4%
of the live 407-drawer corpus invisible to semantic recall. Only 66 of
407 drawers were fully searchable; the median drawer was 3.2x the
window. Every drawer was being compared on its opening boilerplate,
which is why recall clustered every hit between distance 1.03 and 1.15.

This model's window is 8,192 tokens. The longest drawer in the live
store is 2,377 tokens, so the entire corpus now fits in one vector —
no chunking, no multi-vector schema, one row per drawer preserved.

**Read the tokenizer, never the description.** fastembed advertises
MiniLM as "256 input tokens truncation" while configuring 128, and
advertised this model correctly at 8192. The description string is not
load-bearing; ``PRODUCTION_TOKEN_WINDOW`` is checked against the live
tokenizer by a seam test.

**The bytes are not Jina's.** Applying that same rule to provenance: this
identifier is what fastembed's registry is *keyed* by, not where the
weights come from. The registry resolves it to
``ModelSource(hf="xenova/jina-embeddings-v2-small-en")`` — a third-party
ONNX re-conversion — and ``ModelSource`` carries no revision field, so a
download takes that repository's ``HEAD`` at the moment it runs and
integrity checking is size-only. Cairntir identifies the locally resolved
ONNX and tokenizer/configuration bytes with a canonical SHA256 manifest and
pins the same model directory for construction. Runtime package versions are
included in this identity; moving a cache directory does not change it.
Older name-only indexes remain unverified until an explicit backed-up rebuild.

"""

PRODUCTION_TOKEN_WINDOW = 8192
"""Input window of :data:`PRODUCTION_MODEL`, in tokens.

Verified against ``tokenizer.truncation['max_length']`` on the real
model by ``test_declared_embedder_window_matches_the_model``. Hardcoding
this number is what let ``cost.py`` report a window 4x too generous for
months, so it gets a check rather than a comment.
"""

PRODUCTION_CHAR_WINDOW = PRODUCTION_TOKEN_WINDOW * 4
"""Character budget for :data:`PRODUCTION_TOKEN_WINDOW`, at 4 chars/token.

Lives here, beside the token window it derives from, so the write path and
the cost report cannot drift apart: ``cost.py`` measured over-window drawers
while ``reindex_embeddings`` did not check at all, which let a rebuild
silently re-truncate the very drawers 1.5.0 widened the window to fit.
"""

PRODUCTION_DIMENSION = 512
"""Output dimension of :data:`PRODUCTION_MODEL`. MiniLM was 384."""


def _inference_batches(texts: Sequence[str]) -> Iterator[list[str]]:
    # Attention pads every row to the longest input and allocates quadratically.
    # Limit the padded batch without changing the stored chunk boundaries.
    start = 0
    while start < len(texts):
        end = start + 1
        longest = len(texts[start])
        while end < min(len(texts), start + 32):
            longest = max(longest, len(texts[end]))
            if (end - start + 1) * longest**2 > 4096**2:
                break
            end += 1
        yield list(texts[start:end])
        start = end


class FastEmbedProvider:
    """Production embedder backed by ``fastembed`` (ONNX Runtime).

    Serves :data:`PRODUCTION_MODEL` at :data:`PRODUCTION_DIMENSION` (512)
    via ONNX Runtime instead of PyTorch.

    **Not** a drop-in replacement for :class:`SentenceTransformerProvider`.
    This docstring claimed exactly that until 1.7.0 — "same output dimension
    and embedding quality (uses the same ``all-MiniLM-L6-v2`` model under the
    hood)" — and both halves stopped being true on 2026-08-10, when the model
    became jina and the dimension went 384 → 512. A vector written by one
    provider is not comparable to a vector written by the other, and mixing
    them requires a full reindex.

    Why this exists: ``import sentence_transformers`` triggers a torch
    import that takes 1-2 minutes on CPU-only machines because torch
    initializes CUDA detection, threading, and a wall of C++ extensions
    the embedder never uses. ONNX Runtime imports in seconds. Subjective
    wall-clock difference on a fresh MCP server boot, observed
    2026-05-03 on a real user box: ~127s → ~5s.

    Lazy-loads the model on first :meth:`embed` call so importing this
    module is free even on machines without ``fastembed`` installed.
    The first :meth:`embed` of a brand-new install downloads the ONNX file
    from Hugging Face Hub into :func:`~cairntir.config.model_cache_dir`;
    subsequent loads on the same machine are near-instant. ``cairntir setup``
    pre-warms that cache so the first user-facing call after install is never
    the slow one. The cache is passed to ``TextEmbedding`` explicitly rather
    than left to fastembed's ambient default — see
    :func:`~cairntir.config.model_cache_dir` for why that default could
    strand a store.

    All model loading and inference happens with ``stdout`` and ``stderr``
    silenced for the same reason documented on
    :class:`SentenceTransformerProvider`: uncontrolled writes from C
    extensions corrupt the JSON-RPC stream when this provider runs
    inside the MCP stdio server.
    """

    DEFAULT_MODEL = PRODUCTION_MODEL

    def __init__(self, model_name: str = DEFAULT_MODEL) -> None:
        """Create a provider; the model is loaded on first use."""
        self._model_name = model_name
        self._model: object | None = None
        self._dim: int | None = None
        self._artifacts: PinnedArtifacts | None = None

    def _pinned_artifacts(self) -> PinnedArtifacts:
        if self._artifacts is None:
            try:
                self._artifacts = PinnedArtifacts(self._model_name)
            except (OSError, RuntimeError, UnicodeError) as exc:
                raise EmbeddingError(f"cannot resolve local embedding artifacts: {exc}") from exc
        return self._artifacts

    def artifact_manifest(self) -> dict[str, Any]:
        """Identify cached bytes without loading a model, downloading or writing files."""
        return self._pinned_artifacts().manifest()

    @property
    def embedding_space_id(self) -> str:
        """Return the identity of the exact pinned artifacts and runtime versions."""
        return self._pinned_artifacts().identity

    def _load(self) -> None:
        _embed_trace(f"fastembed _load start model={self._model_name!r}")
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:
            raise EmbeddingError(
                "fastembed is not installed; reinstall Cairntir's core dependencies"
            ) from exc
        from cairntir.config import model_cache_dir

        cache = self._artifacts.cache if self._artifacts is not None else model_cache_dir()
        try:
            if self._artifacts is None:
                try:
                    self._pinned_artifacts()
                except MissingArtifactsError:
                    # Only absent assets permit acquisition. Malformed registry,
                    # path containment and runtime evidence errors fail closed.
                    with _silence_io():
                        TextEmbedding(model_name=self._model_name, cache_dir=str(cache))
                    self._pinned_artifacts()
            artifacts = self._pinned_artifacts()
            artifacts.verify()
            with _silence_io():
                model = TextEmbedding(
                    model_name=self._model_name,
                    cache_dir=str(artifacts.cache),
                    specific_model_path=str(artifacts.root),
                    local_files_only=True,
                )
        except Exception as exc:
            offline = os.environ.get("HF_HUB_OFFLINE") == "1"
            hint = (
                "offline mode is on (HF_HUB_OFFLINE=1), so it will not be fetched. "
                "Run `cairntir setup` to obtain complete assets in that directory."
                if offline
                else "explicit setup can acquire assets if the network allows."
            )
            raise EmbeddingError(
                f"embedding model {self._model_name!r} is not available or failed "
                f"artifact validation in cache {cache}; {hint} Cause: {exc}"
            ) from exc
        _embed_trace("fastembed TextEmbedding constructed; reading dimension via probe")
        # fastembed doesn't expose dimension directly. Embed a tiny probe
        # to read it. The probe also forces the ONNX session to warm up,
        # so subsequent embed() calls don't pay any first-use overhead.
        try:
            with _silence_io():
                probe = list(model.embed(["dimension probe"]))
        except Exception as exc:
            raise EmbeddingError(f"model dimension probe failed: {exc}") from exc
        if not probe:
            raise EmbeddingError(f"model {self._model_name} returned no probe vectors")
        dim = len(probe[0])
        if dim != artifacts.dimension:
            raise EmbeddingError(
                f"model dimension {dim} differs from pinned manifest {artifacts.dimension}"
            )
        self._model = model
        self._dim = int(dim)
        _embed_trace(f"fastembed _load complete dim={self._dim}")

    @property
    def dimension(self) -> int:
        """Return the embedding dimension, loading the model if needed."""
        if self._dim is None:
            self._load()
        if self._dim is None:  # pragma: no cover — _load guarantees this
            raise EmbeddingError("dimension still None after _load — provider is in a broken state")
        return self._dim

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed texts using the underlying fastembed model."""
        _embed_trace(f"fastembed embed enter n={len(texts)} model_loaded={self._model is not None}")
        if self._model is None:
            self._load()
        if self._model is None:  # pragma: no cover — _load guarantees this
            raise EmbeddingError("model still None after _load — provider is in a broken state")
        try:
            _embed_trace("fastembed embed entering encode")
            with _silence_io():
                vectors = []
                for batch in _inference_batches(texts):
                    encoded = list(self._model.embed(batch))  # type: ignore[attr-defined]
                    if len(encoded) != len(batch):
                        raise EmbeddingError("fastembed returned an incomplete batch")  # noqa: TRY301
                    vectors.extend(encoded)
            _embed_trace(f"fastembed embed encode complete n_vecs={len(vectors)}")
        except Exception as exc:
            _embed_trace(f"fastembed embed encode FAILED {type(exc).__name__}: {exc}")
            raise EmbeddingError(f"fastembed encode failed: {exc}") from exc
        return [[float(x) for x in row] for row in vectors]

    def embed_query_readonly(self, query: str) -> list[float]:
        """Embed using existing local assets, without download or diagnostic file writes."""
        if self._model is None:
            artifacts = self._pinned_artifacts()
            artifacts.verify()
            try:
                from fastembed import TextEmbedding

                with _silence_io():
                    self._model = TextEmbedding(
                        model_name=self._model_name,
                        cache_dir=str(artifacts.cache),
                        specific_model_path=str(artifacts.root),
                        local_files_only=True,
                    )
            except Exception as exc:
                raise EmbeddingError(
                    f"task embedding model {self._model_name!r} is unavailable "
                    f"locally in {artifacts.cache}: {exc}"
                ) from exc
        try:
            with _silence_io():
                vectors = list(self._model.embed([query]))  # type: ignore[attr-defined]
        except Exception as exc:
            raise EmbeddingError(f"local task embedding failed: {exc}") from exc
        if len(vectors) != 1:
            raise EmbeddingError("task embedding returned an invalid vector count")
        vector = [float(x) for x in vectors[0]]
        if self._artifacts is not None and len(vector) != self._artifacts.dimension:
            raise EmbeddingError("task vector dimension differs from pinned artifact manifest")
        self._dim = len(vector)
        return vector


class SentenceTransformerProvider:
    """Production embedder backed by ``sentence-transformers``.

    Lazy-loads the model on first :meth:`embed` call so importing this module
    is free even on machines without the heavy dependency installed.

    All model loading and inference happens with ``stdout``/``stderr``
    silenced. ``sentence-transformers``, ``transformers``, and ``torch``
    write progress bars and architecture-mismatch tables directly to
    ``stdout`` during ``__init__`` (see "BertModel LOAD REPORT" in the
    upstream code). When this provider runs inside the MCP stdio server,
    that output corrupts the JSON-RPC stream Claude Code is reading,
    which wedges every subsequent tool call indefinitely (observed
    2026-04-25 on a real user box: 20+ minutes per stuck session).
    Silencing fixes the corruption at the source — production callers
    never want progress bars in their tool responses anyway.
    """

    def __init__(self, model_name: str = "all-MiniLM-L6-v2") -> None:
        """Create a provider; the model is loaded on first use."""
        self._model_name = model_name
        self._model: object | None = None
        self._dim: int | None = None

    @property
    def embedding_space_id(self) -> str:
        """Return the model/runtime identity without loading the model."""
        return f"sentence-transformers/text-embedding-v1/model={self._model_name}/normalize=true"

    def _load(self) -> None:
        _embed_trace(f"_load start model={self._model_name!r}")
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:
            raise EmbeddingError(
                "sentence-transformers is not installed; install `cairntir[legacy-embeddings]`"
            ) from exc
        _embed_trace(
            "_load sentence_transformers imported; entering silence + SentenceTransformer()"
        )
        with _silence_io():
            model = SentenceTransformer(self._model_name)
        _embed_trace("_load SentenceTransformer constructed; reading dimension")
        dim = model.get_sentence_embedding_dimension()
        if dim is None:
            raise EmbeddingError(f"model {self._model_name} reported no embedding dimension")
        self._model = model
        self._dim = int(dim)
        _embed_trace(f"_load complete dim={self._dim}")

    @property
    def dimension(self) -> int:
        """Return the embedding dimension, loading the model if needed."""
        if self._dim is None:
            self._load()
        if self._dim is None:  # pragma: no cover — _load guarantees this
            raise EmbeddingError("dimension still None after _load — provider is in a broken state")
        return self._dim

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed texts using the underlying sentence-transformers model."""
        _embed_trace(f"embed enter n={len(texts)} model_loaded={self._model is not None}")
        if self._model is None:
            self._load()
        if self._model is None:  # pragma: no cover — _load guarantees this
            raise EmbeddingError("model still None after _load — provider is in a broken state")
        try:
            _embed_trace("embed entering encode")
            with _silence_io():
                vectors = self._model.encode(  # type: ignore[attr-defined]
                    list(texts),
                    normalize_embeddings=True,
                    convert_to_numpy=True,
                )
            _embed_trace(f"embed encode complete n_vecs={len(vectors)}")
        except Exception as exc:
            _embed_trace(f"embed encode FAILED {type(exc).__name__}: {exc}")
            raise EmbeddingError(f"sentence-transformers encode failed: {exc}") from exc
        return [[float(x) for x in row] for row in vectors]


def _embed_trace(message: str) -> None:
    """Best-effort diagnostic trace into the MCP server log.

    Embedder code can be reached from many call paths (CLI, MCP server,
    direct Python). Only the MCP server has a log file; in other
    contexts, fall through silently. We reuse the MCP server's
    ``_trace`` helper to keep one timeline across the whole stack.
    """
    try:
        from cairntir.mcp.server import _trace as _mcp_trace

        _mcp_trace(f"embed: {message}")
    except (ImportError, OSError):
        return


def _cached_hub_snapshot(source: str, cache: Path) -> Path | None:
    """Resolve only the selected local Hub snapshot, including incomplete ones."""
    if (
        not isinstance(source, str)
        or any(part in {"", ".", ".."} for part in source.split("/"))
        or any(char in source for char in "\\:\x00")
    ):
        raise EmbeddingError("invalid embedding Hub repository identifier")
    repository = (cache / ("models--" + source.replace("/", "--"))).resolve()
    if not repository.is_relative_to(cache):
        raise EmbeddingError("embedding Hub repository escapes the configured cache")
    if not repository.exists():
        return None
    if not repository.is_dir():
        raise EmbeddingError("embedding Hub repository is not a directory")
    reference = (repository / "refs" / "main").resolve()
    if not reference.is_relative_to(repository):
        raise EmbeddingError("embedding Hub reference escapes its repository")
    try:
        with reference.open(encoding="utf-8") as stream:
            revision = stream.read(257)
    except FileNotFoundError:
        revision = "main"
    if (
        not revision
        or len(revision) > 256
        or revision != revision.strip()
        or revision in {".", ".."}
        or any(char in revision for char in "/\\:\x00\r\n")
    ):
        raise EmbeddingError("invalid local embedding Hub reference")
    selected = (repository / "snapshots" / revision).resolve()
    if not selected.is_relative_to(repository):
        raise EmbeddingError("embedding Hub snapshot escapes its repository")
    return selected if selected.exists() else None


def _cached_fastembed_model(model_name: str, cache: Path) -> Path:
    from fastembed import TextEmbedding

    description = next(
        (
            item
            for item in TextEmbedding.list_supported_models()
            if str(item["model"]).casefold() == model_name.casefold()
        ),
        None,
    )
    if description is None:
        raise EmbeddingError(f"unsupported local task embedding model {model_name!r}")
    model_file = str(description["model_file"])
    source = description["sources"].get("hf")
    if source:
        snapshot = _cached_hub_snapshot(source, cache)
        if snapshot is not None:
            return snapshot
    partial: Path | None = None
    for directory in (
        cache / model_name.split("/")[-1],
        cache / f"fast-{model_name.split('/')[-1]}",
    ):
        if (directory / model_file).exists():
            return directory
        if directory.exists() or directory.is_symlink():
            if not directory.is_dir():
                raise EmbeddingError(f"embedding model cache entry is not a directory: {directory}")
            if partial is None:
                partial = directory
    if partial is not None:
        return partial
    raise MissingArtifactsError(f"no existing local assets for task embedding model {model_name!r}")


def embed_query_readonly(provider: EmbeddingProvider, query: str) -> list[float]:
    """Use a provider's pure query route when available, retaining custom provider support."""
    if isinstance(provider, FastEmbedProvider):
        return provider.embed_query_readonly(query)
    if isinstance(provider, SentenceTransformerProvider):
        raise EmbeddingError(
            "read-only task embedding requires FastEmbed or a local custom provider"
        )
    vectors = provider.embed([query])
    if len(vectors) != 1:
        raise EmbeddingError("task embedding returned an invalid vector count")
    return vectors[0]


def embedding_space_id(provider: EmbeddingProvider) -> str:
    """Return a stable identity for vectors produced by ``provider``.

    Concrete Cairntir providers expose an explicit identity containing the
    algorithm/runtime and model. Third-party providers that predate v1.2
    remain source-compatible: their fully qualified class name becomes the
    identity. Such providers should add an ``embedding_space_id`` property
    whenever constructor options can change vector meaning.
    """
    explicit = getattr(provider, "embedding_space_id", None)
    if explicit is not None:
        value = str(explicit).strip()
        if not value:
            raise EmbeddingError("embedding_space_id must be a non-empty string")
        return value
    cls = type(provider)
    return f"python-provider-v1/{cls.__module__}.{cls.__qualname__}"


def production_embedding_provider() -> EmbeddingProvider:
    """Construct Cairntir's single production embedding provider."""
    return FastEmbedProvider()


@contextlib.contextmanager
def _silence_io() -> Iterator[None]:
    """Redirect stdout and stderr to /dev/null at the OS file-descriptor level.

    ``contextlib.redirect_stdout`` only swaps ``sys.stdout``; it doesn't
    catch direct writes to fd 1 from C extensions like ``torch`` and
    ``transformers``. We dup the real fds, point fd 1/2 at devnull,
    yield, then restore. Failure to restore would silence the rest of
    the process — guarded with ``try/finally``.
    """
    saved_stdout_fd = os.dup(1)
    saved_stderr_fd = os.dup(2)
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    # Also redirect the Python-level streams so any Python code that
    # writes via sys.stdout (rather than the raw fd) also goes nowhere.
    saved_sys_stdout = sys.stdout
    saved_sys_stderr = sys.stderr
    try:
        os.dup2(devnull_fd, 1)
        os.dup2(devnull_fd, 2)
        sys.stdout = io.StringIO()
        sys.stderr = io.StringIO()
        yield
    finally:
        sys.stdout = saved_sys_stdout
        sys.stderr = saved_sys_stderr
        os.dup2(saved_stdout_fd, 1)
        os.dup2(saved_stderr_fd, 2)
        os.close(saved_stdout_fd)
        os.close(saved_stderr_fd)
        os.close(devnull_fd)
