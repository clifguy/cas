"""Independent production requests over invented PostgreSQL rows."""

import hashlib
import json
import math
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.embedding_nomic import MODEL_REVISIONS, NOMIC_MODEL_NAME
from sage.adapters.stubs import SeededEmbeddingProvider
from sage.config import STORED_CONFIG_CONTEXT, VaultConfig
from sage.models.schemas import DiscoverRequest
from sage.services import retrieval
from sage.services.retrieval import RetrievalService
from sage.services.vault_registry import VaultRegistryService
from sage.storage.postgres.graph_store import PostgresGraphStore
from scripts.private_evaluation import storage
from scripts.private_evaluation.__main__ import _evaluate
from scripts.private_evaluation.refusals import Reason, Refused
from tests.helpers.private_evaluation import (
    SENTINELS,
    environment,
    invented_source,
    postgres_bin,
    private_directory,
    put,
    queries,
    settings,
    short_directory,
)
from tests.sage.test_private_evaluation_copying import ALPHA as A
from tests.sage.test_private_evaluation_copying import BETA as B
from tests.sage.test_private_evaluation_copying import GAMMA as C
from tests.sage.test_private_evaluation_copying import vector
from tests.sage.test_private_evaluation_rebuilding import execute
from tests.sage.test_private_evaluation_storage import configured

NOW = datetime(2026, 1, 2, tzinfo=UTC)
MODEL = {"name": NOMIC_MODEL_NAME, "revision": MODEL_REVISIONS[NOMIC_MODEL_NAME]}
PARAMS = {"limit": 3, "cutoffs": [1, 3], "rebuild": True}
QUERY = {"id": "one", "type": "topic", "text": "delta", "targets": [B]}
RAW = "raw-semantic"
HYBRID = "raw-hybrid"
SERVICE = "service-semantic"
BOTH = "service-hybrid"


class East(SeededEmbeddingProvider):
    async def embed(self, texts):
        return [[1.0] + [0.0] * 767 for _ in texts]


@pytest.fixture
def source(pg_dsn, tmp_path):
    with invented_source(pg_dsn) as made:
        config = VaultRegistryService.get_default_config(made.vault, "Atlas", "Author")
        config["vault"].update(
            storage_root=str(tmp_path / "sources"), brain_root=str(tmp_path / "brain")
        )
        with psycopg.connect(pg_dsn) as conn:
            conn.execute(sql.SQL("SET search_path TO {},public").format(sql.Identifier(made.vault)))
            conn.execute("UPDATE vault_config SET config=%s", (Jsonb(config),))
            conn.execute(
                """UPDATE documents SET title='Marsh',doc_type='document',
                lifecycle_status='active',created_at='2025-01-01T00:00:00Z',
                updated_at='2025-01-01T00:00:00Z',source_content_hash=%s""",
                ("sha256:" + "b" * 64,),
            )
            conn.execute("UPDATE documents SET title='Delta' WHERE id=%s", (C,))
            conn.execute(
                "UPDATE documents SET tags=%s,project='field' WHERE id=%s", (Jsonb(["École"]), B)
            )
            conn.execute("INSERT INTO document_tags VALUES (%s,'École')", (B,))
            for key, body, v in [
                (A, "reeds", vector(1)),
                (B, "delta", vector(1, 0.6)),
                (C, "pond", vector(1, 1)),
            ]:
                conn.execute(
                    """INSERT INTO chunks (document_id,content,heading_path,
                    chunk_index,section_index,embedding,project,doc_type,lifecycle_status)
                    SELECT id,%s,'Waters',0,0,%s,project,doc_type,lifecycle_status
                    FROM documents WHERE id=%s""",
                    (body, v, key),
                )
        yield made, VaultConfig.model_validate(config, context=STORED_CONFIG_CONTEXT)


@pytest.fixture
async def pool(source):
    made, _ = source
    async with storage.DisposableServer("localhost", made.dsn, "test").pool(made.vault) as pool:
        yield pool


async def modes(source, pool, text="delta", filters=None, limit=3, now=NOW):
    from scripts.private_evaluation.baseline import open_services, run_modes

    return await run_modes(open_services(pool, East(), source[1]), text, limit, filters, now)


def ids(rows):
    return [row["id"] for row in rows]


def digest(text):
    return None if text is None else hashlib.sha256(text.encode()).hexdigest()


async def production(pool, config, text, filters, instant):
    graph = PostgresGraphStore(pool)
    content = PostgresContentStore(pool)
    service = RetrievalService(graph, content, East(), config)
    raw = dict(filters)
    if "document_ids" in raw:
        raw["document_id"] = raw.pop("document_ids")
    [v] = await East().embed([text])
    expected = {}
    for name in [RAW, HYBRID]:
        if "tags" in filters or "provenance" in filters:
            expected[name] = None
            continue
        rows = (
            await content.search_semantic(v, 3, raw or None)
            if name == RAW
            else await service._hybrid_rrf(v, text, 3, filters=raw or None)
        )
        expected[name] = [
            dict(
                id=r.document_id,
                heading=r.heading_path,
                section=r.section_index,
                score=r.score,
                passages=r.matched_passage_count,
                sections=r.matched_chunk_count,
                title_only=r.is_document_surface,
                excerpt=digest(r.content),
            )
            for r in rows
        ]
    with patch.object(retrieval, "datetime") as clock:
        clock.now.return_value = instant
        for name in [SERVICE, BOTH]:
            request = DiscoverRequest(
                mode="semantic",
                query=text,
                limit=3,
                filters=filters or None,
                use_hybrid=name == BOTH,
                response_mode="full",
            )
            result = await service.discover(request)
            expected[name] = [
                dict(
                    id=r.document.id,
                    heading=r.heading_path,
                    score=r.relevance_score,
                    passages=r.matched_passage_count,
                    sections=r.matched_chunk_count,
                    title_only=0 in (r.matched_passage_count, r.matched_chunk_count),
                    excerpt=digest(r.chunk_content),
                )
                for r in result.results
            ]
    return expected


def binaries():
    folder = postgres_bin()
    shared = subprocess.check_output(
        [folder / "pg_config", "--sharedir"], timeout=10, text=True
    ).strip()

    if not (Path(shared) / "extension/vector.control").exists():
        pytest.skip("disposable server lacks pgvector")
    return str(folder)


async def evidence(source, monkeypatch, approved, provider=None, population="all", params=PARAMS):
    from scripts.private_evaluation import baseline

    made, _ = source
    monkeypatch.setattr(baseline, "make_provider", lambda model: provider or East())
    config = configured(
        made,
        experiment="retrieval-baseline",
        parameters=params,
        model=MODEL,
        population=population,
        lifecycle_states=["active", "archived"],
        postgres_bin=binaries(),
    )
    with short_directory() as root:
        (root / "tmp").mkdir()
        original = baseline.open_services
        paths = []

        def observe(pool, provider, settings):
            vault = settings.vault
            paths.append((Path(vault.storage_root), Path(vault.brain_root)))
            return original(pool, provider, settings)

        with patch.object(baseline, "open_services", observe):
            await _evaluate(root, config, approved, SENTINELS["password"])
        expected = (root / "tmp" / "storage_root", root / "tmp" / "brain_root")
        assert paths == [expected] * (2 if params["rebuild"] else 1)
        assert all(path.is_dir() for path in expected)
        records = [json.loads(line) for line in (root / "queries.jsonl").read_text().splitlines()]
        return records, json.loads((root / "copies.json").read_text())


@pytest.mark.parametrize("part", [False, True])
async def test_copy_answers_as_production_does(source, pool, monkeypatch, part):
    await execute(
        pool,
        """INSERT INTO chunks(document_id,heading_path,content,chunk_index,
        section_index,embedding,doc_type,lifecycle_status)
        SELECT document_id,heading_path,content,n,n,embedding,doc_type,lifecycle_status
        FROM chunks CROSS JOIN generate_series(1,35) n WHERE document_id=%s""",
        A,
    )
    await execute(pool, "UPDATE documents SET document_date='2026-01-01' WHERE id=%s", B)
    approved = [
        QUERY,
        dict(QUERY, id="tags", filters={"tags": ["École"]}),
        dict(QUERY, id="accent", text="école"),
        dict(QUERY, id="project", filters={"project": "field"}),
    ]
    records, copies = await evidence(
        source,
        monkeypatch,
        approved,
        population=[A, B] if part else "all",
        params=dict(PARAMS, rebuild=False),
    )
    assert len(records) == 4 and copies["stored"]["documents"] == (2 if part else 3)
    assert "rebuilt" not in copies
    for row, q in zip(records, approved, strict=True):
        filters = dict(q.get("filters", {}))
        if part:
            filters["document_ids"] = [A, B]
        data = row["evidence"]
        assert "rebuilt" not in data
        expected = await production(
            pool, source[1], q["text"], filters, datetime.fromisoformat(data["now"])
        )
        assert data["stored"] == expected
        if q["id"] == "tags":
            assert ids(expected[SERVICE]) == [B]
        if q["id"] == "accent":
            assert expected[SERVICE][0]["id"] == B


async def test_each_mode_is_its_own(source, pool):
    results = await modes(source, pool)
    assert {k: ids(v) for k, v in results.items()} == {
        RAW: [A, B, C],
        HYBRID: [B, A, C],
        SERVICE: [C, A, B],
        BOTH: [C, B, A],
    }


async def test_ranking_details(source, pool):
    await execute(pool, "UPDATE chunks SET embedding=%s", vector(1))
    data = await modes(source, pool)
    assert ids(data[RAW]) == [A, B, C] and ids(data[SERVICE])[0] == C
    assert [r["score"] for r in data[RAW]] == [1.0] * 3
    for key, value in [("project", "field"), ("tags", ["École"])]:
        assert ids((await modes(source, pool, filters={key: value}))[SERVICE]) == [B]
    for table in ("documents", "chunks"):
        key = "id" if table == "documents" else "document_id"
        await execute(
            pool,
            sql.SQL(
                "UPDATE {} SET lifecycle_status='archived',doc_type='reference' WHERE {}=%s"
            ).format(sql.Identifier(table), sql.Identifier(key)),
            A,
        )
    for key, value in [("lifecycle_status", "archived"), ("doc_type", "reference")]:
        assert ids((await modes(source, pool, filters={key: value}))[RAW]) == [A]
    await execute(pool, "UPDATE documents SET semantic_abstract='estuary' WHERE id=%s", B)
    abstract = (await modes(source, pool, "estuary"))[SERVICE]
    assert ids(abstract) == [B, C, A] and abstract[0]["score"] > 1
    await execute(pool, "UPDATE documents SET document_date='2026-01-02' WHERE id=%s", C)
    recent = (await modes(source, pool, "stream"))[SERVICE]
    assert ids(recent) == [C, B, A] and recent[0]["score"] > 1
    await execute(pool, "UPDATE chunks SET embedding=NULL WHERE document_id=%s", A)
    await execute(pool, "UPDATE chunks SET embedding=%s WHERE document_id=%s", vector(0), B)
    await execute(
        pool,
        """INSERT INTO chunks(document_id,heading_path,content,chunk_index,embedding)
        VALUES (%s,'','legacy',-1,%s)""",
        A,
        vector(1),
    )
    assert ids((await modes(source, pool))[RAW]) == [C]
    assert await execute(pool, "SELECT count(*) FROM chunks WHERE chunk_index=-1") == [(1,)]
    await execute(
        pool,
        """INSERT INTO document_surface(document_id,matchable,orienting,embedding,
        authored_embedding) VALUES (%s,'Map','',%s,true)""",
        A,
        vector(1),
    )
    raw = (await modes(source, pool))[RAW]
    assert raw[0]["id"] == A and raw[0]["title_only"]
    await execute(
        pool,
        """INSERT INTO chunks(document_id,heading_path,content,chunk_index,
        section_index,embedding) SELECT %s,'Bank','reed',n,0,%s FROM generate_series(1,20) n""",
        C,
        vector(1),
    )
    many = (await modes(source, pool))[RAW]
    assert ids(many) == [A, C] and many[1]["sections"] == 1 and many[1]["passages"] == 3


async def test_the_clock_is_fixed_and_restored(source, pool):
    await execute(pool, "UPDATE documents SET document_date='2026-01-01'")
    for day in (1, 2):
        with patch.object(retrieval, "datetime") as clock:
            clock.now.return_value = NOW + timedelta(days=day)
            data = await modes(source, pool)
            assert data[SERVICE][0]["score"] == pytest.approx(1.1 * (1 + 0.1 * 2 ** (-1 / 365)))
            assert retrieval.datetime is clock
            with patch.object(East, "embed", side_effect=RuntimeError), pytest.raises(RuntimeError):
                await modes(source, pool)
            assert retrieval.datetime is clock


async def test_scores_are_postgresqls(source, pool):
    await execute(pool, "UPDATE chunks SET embedding=%s WHERE document_id=%s", vector(1, 0.0001), A)
    await execute(pool, "UPDATE chunks SET embedding=%s WHERE document_id=%s", vector(1), B)
    ranked = await execute(
        pool,
        "SELECT document_id,1-(embedding <=> %s::vector) AS s FROM chunks ORDER BY 2 DESC,1",
        vector(1),
    )
    assert 1 / math.sqrt(1 + 0.0001**2) < 1 and ranked[0][1] == ranked[1][1]
    assert [(r["id"], r["score"]) for r in (await modes(source, pool))[RAW]] == ranked


async def test_changed_results_name_their_differences(source, pool, monkeypatch):
    from scripts.private_evaluation.rebuilding import rebuild

    class Compass(East):
        async def embed(self, texts):
            values = {
                "Waters\n\nreeds delta": (1, 0.2),
                "Delta\n\ndelta": (1, 0.6),
                "Waters\n\npond": (0, 1),
                "delta": (1, 0),
            }
            return [list(map(float, values.get(t, (-1, 0)))) + [0.0] * 766 for t in texts]

    await execute(pool, "UPDATE documents SET title='Marsh',tags='[]'")
    await execute(pool, "DELETE FROM document_tags")
    await execute(pool, "UPDATE chunks SET content='reeds delta' WHERE document_id=%s", A)
    await execute(pool, "UPDATE chunks SET heading_path='Delta' WHERE document_id=%s", B)
    await rebuild(pool, Compass(), [A, B, C])
    await execute(pool, "UPDATE chunks SET embedding=%s WHERE document_id=%s", vector(1), C)
    [row], copies = await evidence(
        source,
        monkeypatch,
        [QUERY],
        Compass(),
        params={"limit": 2, "cutoffs": [1, 2], "rebuild": True},
    )
    data = row["evidence"]
    assert copies["documents"][C]["differences"] == ["vector_differs"]
    assert data["changes"][RAW]["differences"][C] == ["vector_differs"]
    assert data["changes"][RAW]["ids"]
    assert ids(data["stored"][HYBRID]) == [B, A]
    assert ids(data["rebuilt"][HYBRID]) == [A, B]
    for side in ("stored", "rebuilt"):
        for mode in (RAW, HYBRID, SERVICE, BOTH):
            order = ids(data[side][mode])
            rank = order.index(B) + 1 if B in order else None
            assert data["scores"][side][mode] == {
                "rank": rank,
                "rr": 1 / rank if rank else 0,
                "success": {"1": int(B in order[:1]), "2": int(B in order[:2])},
            }
    delta = data["changes"][HYBRID]
    assert delta["order"] and not delta["ids"] and delta["through_rank"]
    assert delta["scores"]
    assert delta["outside_count"] == 1 and delta["differences"] == {}


async def test_a_change_in_counts_alone_is_reported(source, pool):
    from scripts.private_evaluation.baseline import changes

    rows = (await modes(source, pool))[RAW]
    for field in ("passages", "sections"):
        changed = [dict(rows[0], **{field: 99}), *rows[1:]]
        result = changes(rows, changed, {})
        assert result["counts"]
        assert not any(
            result[k] for k in ("ids", "order", "scores", "headings", "excerpts", "through_rank")
        )


async def test_an_outside_difference_alone_does_not_reach_the_ranking(source, pool):
    from scripts.private_evaluation.baseline import changes

    rows = (await modes(source, pool, limit=2))[RAW]
    assert C not in ids(rows)
    outside = {C: {"differences": ["division"]}}
    same = changes(rows, rows, outside)
    assert same["outside_count"] == 1 and same["through_rank"] is False
    assert changes(rows, rows[::-1], outside)["through_rank"] is True


async def test_a_querys_own_documents_are_not_widened(source, pool, monkeypatch):
    approved = [
        dict(QUERY, filters={"document_ids": [B, C]}),
        dict(QUERY, id="empty", filters={"document_ids": [C]}),
        dict(QUERY, id="absent", targets=[C]),
    ]
    records, _ = await evidence(source, monkeypatch, approved, population=[A, B])
    for side in ("stored", "rebuilt"):
        assert all(ids(rows) == [B] for rows in records[0]["evidence"][side].values())
    assert [r["reason"] for r in records[1:]] == ["target_outside_population"] * 2


async def test_baselines_are_not_mixed(source, pool, monkeypatch):
    await execute(pool, "UPDATE chunks SET content=repeat('reed ',600) WHERE document_id=%s", A)
    await execute(pool, "UPDATE chunks SET keyword_content='pond' WHERE document_id=%s", C)
    [row], copies = await evidence(source, monkeypatch, [QUERY])
    data = row["evidence"]
    assert copies["documents"][A]["marks"] == ["no_stored_configuration"]
    assert copies["documents"][C]["marks"] == ["not_redivided", "no_stored_configuration"]
    assert "division" in copies["documents"][A]["differences"]
    old = digest("reed " * 600)
    assert data["stored"][RAW][0]["excerpt"] == old
    assert data["rebuilt"][RAW][0]["id"] == A and data["rebuilt"][RAW][0]["excerpt"] != old
    assert data["changes"][RAW]["excerpts"]
    assert data["scores"]["stored"][RAW] == {"rank": 2, "rr": 0.5, "success": {"1": 0, "3": 1}}


def test_settings_and_queries_are_checked(source):
    from scripts.private_evaluation.baseline import validate

    config = configured(source[0], model=MODEL, parameters=PARAMS)
    validate(config, [QUERY, dict(QUERY, id="longest", text="r" * 32768)])
    for params, model, query in [
        (dict(PARAMS, unknown=True), MODEL, QUERY),
        (dict(PARAMS, limit=True, cutoffs=[1]), MODEL, QUERY),
        (dict(PARAMS, rebuild=1), MODEL, QUERY),
        (dict(PARAMS, cutoffs=[]), MODEL, QUERY),
        (dict(PARAMS, cutoffs=[4]), MODEL, QUERY),
        (dict(PARAMS, cutoffs=[0]), MODEL, QUERY),
        (dict(PARAMS, cutoffs=[True]), MODEL, QUERY),
        (dict(PARAMS, cutoffs=[1, 1]), MODEL, QUERY),
        (PARAMS, None, QUERY),
        (PARAMS, dict(MODEL, revision="wrong"), QUERY),
        (PARAMS, MODEL, dict(QUERY, other="x")),
        (PARAMS, MODEL, dict(QUERY, text="r" * 32769)),
        (PARAMS, MODEL, dict(QUERY, filters={"wrong": 1})),
        (PARAMS, MODEL, dict(QUERY, filters=[])),
        (PARAMS, MODEL, dict(QUERY, filters={"document_ids": None})),
        (PARAMS, MODEL, dict(QUERY, filters={"project": ""})),
        (PARAMS, MODEL, dict(QUERY, targets=[])),
    ]:
        with pytest.raises(Refused) as exc:
            validate(configured(source[0], model=model, parameters=params), [query])
        assert exc.value.reason is Reason.EXPERIMENT_INPUT


def test_the_run_is_complete_and_private(source):
    made, _ = source
    with short_directory() as root:
        inputs = private_directory(root / "input")
        output = private_directory(root / "out")
        put(
            inputs / "settings.json",
            settings(
                vault=made.vault,
                source=made.source,
                lifecycle_states=["active"],
                model=MODEL,
                parameters=PARAMS,
                experiment="retrieval-baseline",
                postgres_bin=binaries(),
            ),
        )
        put(inputs / "queries.json", queries(dict(QUERY, text=SENTINELS["query"])))
        put(inputs / "password", SENTINELS["password"].encode())

        def command(*args):
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from scripts.private_evaluation import baseline; "
                    "from sage.adapters.stubs import SeededEmbeddingProvider; "
                    "baseline.make_provider=lambda model: SeededEmbeddingProvider(); "
                    "from scripts.private_evaluation.__main__ import main;exit(main())",
                    *args,
                ],
                env=environment(),
                capture_output=True,
                text=True,
                timeout=120,
                cwd=root,
            )
            for private in (
                SENTINELS["query"],
                SENTINELS["password"],
                made.vault,
                A,
                B,
                C,
                str(root),
            ):
                assert private not in result.stdout + result.stderr
            assert result.returncode == 0, result.stderr

        command("approve", inputs, "Reader")
        command("run", inputs, output)
        [folder] = (output / "runs").iterdir()
        command("verify", output, folder.name)
        assert (folder / "copies.json").stat().st_mode & 0o777 == 0o600
        assert json.loads((folder / "queries.jsonl").read_text())["outcome"] == "scored"
        for f in output.rglob("*"):
            if f.is_file() and folder not in f.parents:
                assert SENTINELS["query"].encode() not in f.read_bytes()


@pytest.mark.parametrize("key", ["created_by", "last_modified_by"])
@pytest.mark.parametrize("value", ["River Writer", "writer-42"])
async def test_author_values_refused_before_creating_copies(source, key, value):
    from scripts.private_evaluation import baseline

    options = configured(
        source[0],
        model=MODEL,
        parameters=PARAMS,
        experiment="retrieval-baseline",
        lifecycle_states=["active"],
        postgres_bin=str(postgres_bin()),
    )
    rejected = dict(QUERY, id="later", filters={"provenance": {key: value}})
    with pytest.raises(Refused) as invalid:
        baseline.validate(options, [QUERY, rejected])
    assert invalid.value.reason is Reason.EXPERIMENT_INPUT
    with (
        short_directory() as root,
        patch.object(storage, "open_source", wraps=storage.open_source) as opening,
        patch.object(storage, "disposable_server", wraps=storage.disposable_server) as start,
        patch.object(storage.DisposableServer, "create_database") as create,
    ):
        with pytest.raises(Refused) as exc:
            await _evaluate(root, options, [QUERY, rejected], SENTINELS["password"])
        assert exc.value.reason is Reason.EXPERIMENT_INPUT
        opening.assert_not_called()
        start.assert_not_called()
        create.assert_not_called()
    baseline.validate(options, [dict(QUERY, filters={"provenance": {key: None}})])


async def test_supported_provenance_matches_partial_production(source, pool, monkeypatch):
    fields = ["created_client", "created_agent", "last_modified_client", "last_modified_agent"]
    approved = []
    for index, key in enumerate(fields):
        value = "reader-" + str(index)
        stored = (
            Jsonb({"name": value, "trust": "asserted", "source": "header"})
            if key.endswith("_agent")
            else value
        )
        await execute(
            pool,
            sql.SQL("UPDATE documents SET {}=%s WHERE id=ANY(%s)").format(sql.Identifier(key)),
            stored,
            [[A, B][index % 2], C],
        )
        approved.append(dict(QUERY, id=key, filters={"provenance": {key: value}}))
    records, _ = await evidence(
        source, monkeypatch, approved, population=[A, B], params=dict(PARAMS, rebuild=False)
    )
    for index, (query, record) in enumerate(zip(approved, records, strict=True)):
        data = record["evidence"]
        filters = {**query["filters"], "document_ids": [A, B]}
        expected = await production(
            pool, source[1], query["text"], filters, datetime.fromisoformat(data["now"])
        )
        for mode in (SERVICE, BOTH):
            assert ids(expected[mode]) == [[A, B][index % 2]]
            assert data["stored"][mode] == expected[mode]
        assert data["stored"][RAW] is data["stored"][HYBRID] is None


async def test_title_only_survives_service_fusion(source, pool, monkeypatch):
    await execute(pool, "DELETE FROM chunks WHERE document_id=%s", A)
    await execute(
        pool,
        """INSERT INTO document_surface
        (document_id,matchable,orienting,embedding,authored_embedding)
        VALUES (%s,'Map','',%s,true)""",
        A,
        vector(1),
    )
    [record], _ = await evidence(
        source,
        monkeypatch,
        [dict(QUERY, text="Map", targets=[A])],
        params=dict(PARAMS, rebuild=False),
    )
    for rows in record["evidence"]["stored"].values():
        assert rows[0]["id"] == A and rows[0]["title_only"]
        assert not any(hit["title_only"] for hit in rows[1:])
    assert record["evidence"]["stored"][BOTH][0]["passages"] is None


async def test_invalid_service_filter_is_experiment_input(source, monkeypatch):
    good = dict(QUERY, filters={"tier3_metadata": {"zone": None}})
    [row], _ = await evidence(source, monkeypatch, [good], params=dict(PARAMS, rebuild=False))
    assert row["outcome"] == "scored"
    bad = dict(QUERY, filters={"tier3_metadata": {"zone": {"any": ["water"]}}})
    with pytest.raises(Refused) as exc:
        await evidence(source, monkeypatch, [bad], params=dict(PARAMS, rebuild=False))
    assert exc.value.reason is Reason.EXPERIMENT_INPUT


async def test_independent_heading_and_title_changes(source, pool):
    from scripts.private_evaluation.baseline import changes

    rows = (await modes(source, pool))[RAW]
    for field, value, flag in [
        ("heading", "New", "headings"),
        ("section", 45, "headings"),
        ("title_only", True, "title_only"),
    ]:
        observed = changes(rows, [dict(rows[0], **{field: value}), *rows[1:]], {})
        assert {k for k, v in observed.items() if v is True} == {flag}


async def test_full_service_excerpts(source, pool):
    body = "river " * 10000
    await execute(pool, "UPDATE chunks SET content=%s WHERE document_id=%s", body, A)
    data = await modes(source, pool, "river", filters={"document_ids": [A]})
    for mode in (SERVICE, BOTH):
        assert ids(data[mode]) == [A]
        assert data[mode][0]["excerpt"] == digest(body)
