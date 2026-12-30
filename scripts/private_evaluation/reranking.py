"""Reorder one ranking's first results with a pinned local reranking model."""

from dataclasses import dataclass

from sage.utils.abstraction_benchmark import _self_rss_bytes

from .refusals import Reason, Refused
from .settings import Model

#: The reordered results' name among the rankings compared.
ARM = "reranked"
#: Models that may be used, each at the one revision that has been measured.
MODELS = {"cross-encoder/ettin-reranker-150m-v1": "025501c4e0f9bbeb4c5b198318e0089ff061cc14"}

_PASSAGE = "passage"
_TITLED = "title-and-passage"
_FIELDS = {"start", "depth", "text", "model"}
_MEASURED = "measured_peak_mib"


@dataclass(frozen=True)
class Rerank:
    #: The ranking whose results are reordered.
    start: str
    #: How many of its first results the model reads.
    depth: int
    text: str
    model: Model
    #: The peak memory of an earlier, smaller run, needed for a whole vault.
    measured_peak_mib: int | None = None


def _require(valid):
    if not valid:
        raise Refused(Reason.EXPERIMENT_INPUT)


def parse(row, starts, limit, whole_vault):
    _require(isinstance(row, dict) and set(row) - {_MEASURED} == _FIELDS)
    _require(isinstance(row["start"], str) and row["start"] in starts)
    _require(type(row["depth"]) is int and 2 <= row["depth"] <= limit)
    _require(row["text"] in (_PASSAGE, _TITLED))
    model = row["model"]
    _require(isinstance(model, dict) and set(model) == {"name", "revision"})
    _require(isinstance(model["name"], str) and model["name"] in MODELS)
    _require(model["revision"] == MODELS[model["name"]])
    if _MEASURED in row:
        _require(type(row[_MEASURED]) is int and row[_MEASURED] >= 1)
    else:
        _require(not whole_vault)
    return Rerank(**row | {"model": Model(**model)})


def peak_mib():
    """The most memory this process has held so far."""
    return _self_rss_bytes() // 2**20


def reading(hit, choice):
    """What the model reads for a result, and whether it is a passage or a title.

    A result found by its title or tags alone has no passage to read.
    """
    title = hit.document.title
    if not hit.chunk_content:
        return "title", "\n".join(filter(None, [title, ", ".join(hit.document.tags or [])]))
    if choice == _PASSAGE:
        return "passage", hit.chunk_content
    return "passage", f"{title}\n{hit.chunk_content}"


class Reranker:
    """Scores each text alone, so no score depends on what else was asked."""

    def __init__(self, model):
        self._model = model
        self.token_limit = model.max_seq_length

    def score(self, query, texts):
        """Each text's score, and the tokens it and the query need uncut.

        A pair over the limit loses tokens from the end of its longer side.
        """
        return [
            (
                float(
                    self._model.predict([(query, text)], batch_size=1, show_progress_bar=False)[0]
                ),
                len(self._model.tokenizer(query, text, truncation=False)["input_ids"]),
            )
            for text in texts
        ]


def load(model):
    """Load from the local cache only, and run once so no query pays for warming up."""
    from sentence_transformers import CrossEncoder

    reranker = Reranker(
        CrossEncoder(
            model.name,
            revision=model.revision,
            device="cpu",
            local_files_only=True,
            trust_remote_code=False,
            model_kwargs={"use_kernels": False},
        )
    )
    reranker.score("warm", ["up"])
    return reranker


def rerank(reranker, query, hits, settings, displacement):
    """The results in the model's order, and what it read to decide.

    Only the first ``depth`` move. A document that another has replaced stays
    below every current one, and equal scores keep the order they came in.
    """
    first = hits[: settings.depth]
    texts = [reading(hit, settings.text) for hit in first]
    scored = reranker.score(query, [text for _, text in texts])
    rows = [
        {"id": hit.document.id, "score": score}
        for hit, (score, _) in zip(first, scored, strict=True)
    ]
    replaced = {
        hit.document.id: displacement.covers(hit.document.doc_type, hit.document.lifecycle_status)
        for hit in first
    }
    rows.sort(key=lambda row: (replaced[row["id"]], -row["score"]))
    read = [
        {
            "id": hit.document.id,
            "from": source,
            "tokens": tokens,
            "trimmed": tokens > reranker.token_limit,
        }
        for hit, (source, _), (_, tokens) in zip(first, texts, scored, strict=True)
    ]
    rest = [{"id": hit.document.id, "score": None} for hit in hits[settings.depth :]]
    return rows + rest, read
