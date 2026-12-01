"""PostgreSQL is authoritative; local storage is an isolated development/test adapter."""

import asyncio
import copy
import json
import uuid

from sqlalchemy import select, text

from app.core.config import Settings
from app.db.session import session_factory
from app.models.entities import ExtractaLote

_local_lock = asyncio.Lock()


async def read_batch(batch_id: uuid.UUID, settings: Settings) -> dict:
    if settings.extracta_storage == "local":
        from app.extracta.batches import load_batch

        return load_batch(batch_id, settings)
    async with session_factory() as session:
        row = await session.get(ExtractaLote, batch_id)
        if row is None:
            raise FileNotFoundError("Lote não encontrado")
        return copy.deepcopy(row.report)


async def write_batch(report: dict, settings: Settings) -> None:
    if settings.extracta_storage == "local":
        from app.extracta.batches import save_batch

        save_batch(report, settings)
        return
    async with session_factory() as session:
        row = await session.get(ExtractaLote, uuid.UUID(report["id"]))
        if row is None:
            session.add(ExtractaLote(id=uuid.UUID(report["id"]), report=copy.deepcopy(report)))
        else:
            row.report = copy.deepcopy(report)
        await session.commit()


async def list_batches(
    settings: Settings, limit: int, offset: int, query: str = "", document_status: str | None = None
) -> list[dict]:
    query = query.strip().lower()
    if settings.extracta_storage == "local":
        reports = []
        for path in settings.extracta_results_dir.glob("*/report.json"):
            report = json.loads(path.read_text(encoding="utf-8"))
            if (
                not query
                and document_status is None
                or any(
                    (document_status is None or doc["status"] == document_status)
                    and (
                        not query
                        or query in doc["filename"].lower()
                        or any(
                            query in str(order.get(field) or "").lower()
                            for order in (doc.get("result") or {}).get("orders", [])
                            for field in ("order_number", "edi_order_number")
                        )
                    )
                    for doc in report["documents"]
                )
            ):
                reports.append(report)
        page = sorted(reports, key=lambda report: report["created_at"], reverse=True)[
            offset : offset + limit
        ]
        return [
            {
                "id": report["id"],
                "created_at": report["created_at"],
                "status": report["status"],
                "documents": [
                    {
                        "id": doc["id"],
                        "filename": doc["filename"],
                        "status": doc["status"],
                        "orders": len((doc.get("result") or {}).get("orders", [])),
                        "order_numbers": [
                            order["order_number"]
                            for order in (doc.get("result") or {}).get("orders", [])
                            if order.get("order_number")
                        ],
                    }
                    for doc in report["documents"]
                ],
            }
            for report in page
        ]
    async with session_factory() as session:
        # Only metadata crosses the DB connection. Evidence, snapshots and audit can be large.
        rows = (
            (
                await session.execute(
                    text("""
            SELECT id, report->>'created_at' AS created_at, report->>'status' AS status,
                COALESCE((SELECT jsonb_agg(jsonb_build_object(
                    'id', d->>'id', 'filename', d->>'filename', 'status', d->>'status',
                    'order_numbers', jsonb_path_query_array(d, '$.result.orders[*].order_number'),
                    'orders', CASE WHEN jsonb_typeof(d->'result'->'orders') = 'array'
                        THEN jsonb_array_length(d->'result'->'orders') ELSE 0 END
                )) FROM jsonb_array_elements(report->'documents') d), '[]'::jsonb) AS documents
            FROM extracta_lote
            WHERE (:query = '' AND CAST(:document_status AS text) IS NULL) OR EXISTS (
                SELECT 1 FROM jsonb_array_elements(report->'documents') d
                WHERE (CAST(:document_status AS text) IS NULL OR d->>'status' = :document_status)
                AND (:query = '' OR strpos(lower(d->>'filename'), :query) > 0 OR EXISTS (
                    SELECT 1 FROM jsonb_array_elements(CASE
                        WHEN jsonb_typeof(d->'result'->'orders') = 'array'
                        THEN d->'result'->'orders' ELSE '[]'::jsonb END) o
                    WHERE strpos(lower(COALESCE(o->>'order_number', '')), :query) > 0
                       OR strpos(lower(COALESCE(o->>'edi_order_number', '')), :query) > 0
                ))
            )
            ORDER BY criado_em DESC, id DESC LIMIT :limit OFFSET :offset
        """),
                    {
                        "limit": limit,
                        "offset": offset,
                        "query": query,
                        "document_status": document_status,
                    },
                )
            )
            .mappings()
            .all()
        )
        return [{**dict(row), "id": str(row["id"])} for row in rows]


async def mutate_batch(batch_id: uuid.UUID, settings: Settings, mutation) -> dict:
    if settings.extracta_storage == "local":
        async with _local_lock:
            report = await read_batch(batch_id, settings)
            mutation(report)
            await write_batch(report, settings)
            return report
    async with session_factory() as session:
        row = (
            await session.execute(
                select(ExtractaLote).where(ExtractaLote.id == batch_id).with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise FileNotFoundError("Lote não encontrado")
        report = copy.deepcopy(row.report)
        mutation(report)
        row.report = report
        await session.commit()
        return report


async def recover_database(settings: Settings) -> None:
    if settings.extracta_storage == "local":
        return
    async with session_factory() as session:
        # Import reports from the first delivery once, without replacing database edits.
        from sqlalchemy.dialects.postgresql import insert

        from app.models.entities import now

        for path in settings.extracta_results_dir.glob("*/report.json"):
            report = json.loads(path.read_text(encoding="utf-8"))
            await session.execute(
                insert(ExtractaLote)
                .values(
                    id=uuid.UUID(report["id"]),
                    report=report,
                    criado_em=now(),
                    atualizado_em=now(),
                )
                .on_conflict_do_nothing(index_elements=["id"])
            )
        rows = (
            (
                await session.execute(
                    select(ExtractaLote).where(
                        ExtractaLote.report["status"].astext.in_(["pending", "processing"])
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            report = copy.deepcopy(row.report)
            report["status"] = "interrupted"
            for doc in report["documents"]:
                if doc["status"] in {"pending", "processing"}:
                    doc["status"] = "interrupted"
                    doc["error"] = "Servidor reiniciado. Reprocesse o documento."
            row.report = report
        await session.commit()
