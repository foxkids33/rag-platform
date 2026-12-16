import os
import uuid

import pytest
from sqlalchemy import delete, text

from app.api.routes.search import SearchRequest, search
from app.core.security import Principal
from app.db.models import Document, DocumentChunk, Workspace
from app.db.session import SessionLocal, engine
from app.services.query_signals import normalize_exact_text

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_DATABASE_TESTS") != "1",
    reason="set RUN_DATABASE_TESTS=1 against a migrated disposable database",
)


@pytest.fixture(autouse=True)
async def dispose_database_pool_after_test():
    yield
    await engine.dispose()


@pytest.mark.asyncio
async def test_common_terms_respect_scope_and_preserve_parent_preview(monkeypatch):
    from app.api.routes import search as search_route

    principal = Principal(subject="owner", tenant_id="test", roles=frozenset(), claims={})
    first, second = uuid.uuid4(), uuid.uuid4()
    vector = [1.0] + [0.0] * 383

    async def embed_query(_query):
        return vector

    monkeypatch.setattr(search_route.embeddings, "embed_query", embed_query)
    async with SessionLocal() as db:
        db.add_all([
            Workspace(id=key, tenant_id=principal.tenant_id, user_id=principal.subject,
                      name="Scope", source_mode="USER_DOCUMENTS")
            for key in (first, second)
        ])
        await db.flush()
        parent = "Таблица измерений " * 900
        visible = uuid.uuid4()
        for doc, workspace, enabled, status in (
            (visible, first, True, "READY"),
            (uuid.uuid4(), first, False, "READY"),
            (uuid.uuid4(), first, True, "FAILED"),
            (uuid.uuid4(), second, True, "READY"),
        ):
            db.add(Document(
                id=doc, workspace_id=workspace, filename="metrics.pdf",
                object_key=f"tests/{doc}/metrics.pdf", mime_type="application/pdf",
                sha256=doc.hex * 2, status=status, search_enabled=enabled, source_type="UPLOAD",
            ))
            await db.flush()
            body = "Common data ARCH-421 " * (1 if doc == visible else 5)
            db.add(DocumentChunk(
                document_id=doc, chunk_index=0, text=body, parent_text=parent,
                normalized_text=normalize_exact_text(body), embedding=vector,
                page_start=8, page_end=8, metadata_={"parent_page_start": 7, "parent_page_end": 9},
                search_vector=text("to_tsvector('simple', 'common data')"),
            ))
        await db.flush()
        for mode in ("lexical", "semantic", "dense", "hybrid"):
            result = await search(
                first, SearchRequest(query="Common data ARCH-421", mode=mode, rerank=False), db, principal,
            )
            assert [r.document_id for r in result.results] == [visible]
            row = result.results[0]
            assert row.parent_text == parent[:search_route.PARENT_PREVIEW_CHARS]
            assert row.parent_text_truncated
            assert (row.parent_page_start, row.parent_page_end) == (7, 9)
            if mode in {"lexical", "hybrid"}:
                assert row.lexical_rank == 1


@pytest.mark.asyncio
async def test_comparison_keeps_best_dense_passage_within_its_parent(monkeypatch):
    from app.api.routes import search as search_route

    principal = Principal(subject="compare", tenant_id="test", roles=frozenset(), claims={})
    workspace_id, document_id, parent = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    query_vector = [1.0] + [0.0] * 383

    async def embed_query(_query):
        return query_vector

    monkeypatch.setattr(search_route.embeddings, "embed_query", embed_query)
    async with SessionLocal() as db:
        db.add(Workspace(
            id=workspace_id, tenant_id=principal.tenant_id, user_id=principal.subject,
            name="Comparisons", source_mode="USER_DOCUMENTS",
        ))
        await db.flush()
        db.add(Document(
            id=document_id, workspace_id=workspace_id, filename="service.txt",
            object_key=f"tests/{document_id}/service.txt", mime_type="text/plain",
            sha256="d" * 64, status="READY", search_enabled=True, source_type="UPLOAD",
        ))
        await db.flush()
        rows = [
            "ARCH-421 Compare storage ARCH-421 Compare storage",
            "ARCH-421 keeps backups for 47 days.",
            "ARCH-422 uses a second location.",
        ]
        for i, body in enumerate(rows):
            db.add(DocumentChunk(
                document_id=document_id, chunk_index=i, text=body,
                parent_chunk_id=parent if i < 2 else None,
                normalized_text=normalize_exact_text(body),
                embedding=query_vector if i == 1 else [0.0, 1.0] + [0.0] * 382,
                metadata_={},
            ))
        await db.flush()
        await db.execute(text(
            "UPDATE document_chunks SET search_vector=to_tsvector('simple', text) "
            "WHERE document_id=:document_id"
        ), {"document_id": document_id})
        response = await search(
            workspace_id,
            SearchRequest(query="Compare storage ARCH-421 and ARCH-422", mode="hybrid", rerank=False),
            db, principal,
        )
        assert {item.chunk_index for item in response.results} == {1, 2}


@pytest.mark.asyncio
async def test_exact_identifier_channel_executes_against_postgres(monkeypatch) -> None:
    workspace_id = uuid.uuid4()
    document_id = uuid.uuid4()
    chunk_id = uuid.uuid4()
    longer_identifier_chunk_id = uuid.uuid4()
    principal = Principal(
        subject="search-db-test",
        tenant_id="search-db-test",
        roles=frozenset(),
        claims={},
    )

    async with SessionLocal() as db:
        workspace = Workspace(
            id=workspace_id,
            tenant_id=principal.tenant_id,
            name="Exact search integration test",
            user_id=principal.subject,
            source_mode="USER_DOCUMENTS",
        )
        document = Document(
            id=document_id,
            workspace_id=workspace_id,
            knowledge_base_version_id=None,
            filename="identifier.txt",
            object_key=f"tests/{document_id}/identifier.txt",
            mime_type="text/plain",
            sha256="f" * 64,
            status="READY",
            search_enabled=True,
            source_type="UPLOAD",
        )
        chunk = DocumentChunk(
            id=chunk_id,
            document_id=document_id,
            parent_chunk_id=None,
            chunk_index=0,
            text="Код blue_kb.942 обозначает точную запись в каталоге.",
            normalized_text=normalize_exact_text(
                "Код blue_kb.942 обозначает точную запись в каталоге."
            ),
            parent_text=None,
            heading=None,
            heading_breadcrumb=None,
            page_start=None,
            page_end=None,
            embedding=None,
            search_vector=None,
            metadata_={},
        )
        longer_identifier_chunk = DocumentChunk(
            id=longer_identifier_chunk_id,
            document_id=document_id,
            parent_chunk_id=None,
            chunk_index=1,
            text="Код BLUE-KB-9421 относится к другой записи.",
            normalized_text=normalize_exact_text(
                "Код BLUE-KB-9421 относится к другой записи."
            ),
            parent_text=None,
            heading=None,
            heading_breadcrumb=None,
            page_start=None,
            page_end=None,
            embedding=None,
            search_vector=None,
            metadata_={},
        )
        db.add(workspace)
        await db.flush()
        db.add(document)
        await db.flush()
        db.add_all([chunk, longer_identifier_chunk])
        await db.commit()

        try:
            response = await search(
                workspace_id,
                SearchRequest(
                    query="Что означает BLUE-KB-942?",
                    limit=5,
                    mode="lexical",
                    rerank=False,
                ),
                db,
                principal,
            )
            assert response.exact_identifiers == ["bluekb942"]
            assert response.results[0].chunk_id == chunk_id
            assert response.results[0].exact_score == 1.0
            assert response.results[0].exact_rank == 1
            assert all(
                item.chunk_id != longer_identifier_chunk_id for item in response.results
            )
            from app.api.routes import search as search_route

            async def embed_query(_query):
                return [1.0] + [0.0] * 383

            monkeypatch.setattr(search_route.embeddings, "embed_query", embed_query)
            dense = await search(
                workspace_id,
                SearchRequest(query="Что означает BLUE-KB-942?", mode="dense", rerank=False),
                db, principal,
            )
            # These chunks have exact text but no vectors: they must not leak
            # into a pure dense model comparison.
            assert dense.exact_identifiers == []
            assert dense.results == []
        finally:
            await db.execute(delete(Workspace).where(Workspace.id == workspace_id))
            await db.commit()


@pytest.mark.asyncio
async def test_soft_lexical_query_breaks_common_exact_identifier_ties() -> None:
    workspace_id = uuid.uuid4()
    document_id = uuid.uuid4()
    relevant_chunk_id = uuid.uuid4()
    noise_chunk_id = uuid.uuid4()
    principal = Principal(
        subject="search-db-test",
        tenant_id="search-db-test",
        roles=frozenset(),
        claims={},
    )

    async with SessionLocal() as db:
        workspace = Workspace(
            id=workspace_id,
            tenant_id=principal.tenant_id,
            name="Lexical tie-break integration test",
            user_id=principal.subject,
            source_mode="USER_DOCUMENTS",
        )
        document = Document(
            id=document_id,
            workspace_id=workspace_id,
            knowledge_base_version_id=None,
            filename="aliases.txt",
            object_key=f"tests/{document_id}/aliases.txt",
            mime_type="text/plain",
            sha256="e" * 64,
            status="READY",
            search_enabled=True,
            source_type="UPLOAD",
        )
        relevant_text = "VOL_ID Normal Cold Ice Glacier"
        noise_text = "VOL_ID unrelated"
        chunks = [
            DocumentChunk(
                id=relevant_chunk_id,
                document_id=document_id,
                parent_chunk_id=None,
                chunk_index=0,
                text=relevant_text,
                normalized_text=normalize_exact_text(relevant_text),
                parent_text=None,
                heading=None,
                heading_breadcrumb=None,
                page_start=None,
                page_end=None,
                embedding=None,
                search_vector=None,
                metadata_={},
            ),
            DocumentChunk(
                id=noise_chunk_id,
                document_id=document_id,
                parent_chunk_id=None,
                chunk_index=1,
                text=noise_text,
                normalized_text=normalize_exact_text(noise_text),
                parent_text=None,
                heading=None,
                heading_breadcrumb=None,
                page_start=None,
                page_end=None,
                embedding=None,
                search_vector=None,
                metadata_={},
            ),
        ]
        db.add(workspace)
        await db.flush()
        db.add(document)
        await db.flush()
        db.add_all(chunks)
        await db.flush()
        await db.execute(
            text(
                """
                UPDATE document_chunks
                SET search_vector = to_tsvector('simple', text)
                WHERE document_id = :document_id
                """
            ),
            {"document_id": document_id},
        )
        await db.commit()

        try:
            response = await search(
                workspace_id,
                SearchRequest(
                    query=(
                        "Какие алиасы Normal, Cold, Ice и Glacier "
                        "сопоставлены с VOL_ID?"
                    ),
                    limit=5,
                    mode="lexical",
                    rerank=False,
                ),
                db,
                principal,
            )
            assert response.exact_identifiers == ["volid"]
            assert response.results[0].chunk_id == relevant_chunk_id
            assert response.results[0].lexical_rank == 1
            assert response.results[0].exact_rank == 1
            assert response.results[1].chunk_id == noise_chunk_id

            lexical_only = await search(
                workspace_id,
                SearchRequest(
                    query="Normal Cold Ice Glacier",
                    limit=5,
                    mode="lexical",
                    rerank=False,
                ),
                db,
                principal,
            )
            assert lexical_only.exact_identifiers == []
            assert lexical_only.results[0].chunk_id == relevant_chunk_id
            assert lexical_only.results[0].lexical_rank == 1
            assert lexical_only.results[0].rrf_score == pytest.approx(1.0 / 61.0)
        finally:
            await db.execute(delete(Workspace).where(Workspace.id == workspace_id))
            await db.commit()
