import asyncio
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import get_settings
from app.extracta import storage
from app.extracta.admission import reserve, run_reserved
from app.extracta.batches import batch_path, prepare_reprocess
from app.extracta.csv_export import generate_items_csv
from app.extracta.excel import generate_batch_excel
from app.extracta.ocr import check_ocr
from app.extracta.review import (
    Approval,
    DocumentCorrection,
    approve,
    audit,
    correct,
    find_document,
    with_review,
)
from app.services.pdf import InvalidPdfError, validate_pdf

router = APIRouter(prefix="/api/extracta", tags=["extracta"])


@router.get("/ready")
async def readiness():
    settings = get_settings()
    return {
        **await asyncio.to_thread(check_ocr, settings),
        "external_ai_enabled": settings.extracta_allow_external_ai,
        "llm_configured": bool(settings.nvidia_api_key and settings.nvidia_model),
    }


class ReprocessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)


@router.post("/lotes/{batch_id}/documentos/{doc_id}/reprocessar", status_code=202)
async def reprocess_document(
    batch_id: uuid.UUID,
    doc_id: uuid.UUID,
    payload: ReprocessRequest,
    background_tasks: BackgroundTasks,
):
    settings = get_settings()
    path = batch_path(batch_id, settings) / f"{doc_id}.pdf"
    if not path.is_file():
        raise HTTPException(409, "PDF original ausente; não é possível reprocessar")
    release = reserve(settings)
    try:
        report = await storage.mutate_batch(
            batch_id,
            settings,
            lambda report: prepare_reprocess(
                report,
                str(doc_id),
                payload.revision,
                settings,
            ),
        )
    except FileNotFoundError as exc:
        release()
        raise HTTPException(404, "Lote não encontrado") from exc
    except BaseException:
        release()
        raise
    background_tasks.add_task(run_reserved, batch_id, settings, release)
    return with_review(report)


@router.post("/lotes", status_code=202)
async def create_batch(
    background_tasks: BackgroundTasks,
    arquivos: Annotated[list[UploadFile], File()],
):
    settings = get_settings()
    release = None
    try:
        release = reserve(settings)
        return await _create_batch(background_tasks, arquivos, settings, release)
    except BaseException:
        if release is not None:
            release()
        raise
    finally:
        for upload in arquivos:
            await upload.close()


async def _create_batch(background_tasks, arquivos, settings, release):
    if len(arquivos) > settings.extracta_max_documents_per_batch:
        raise HTTPException(422, "Quantidade de documentos excede o limite do lote")
    readiness = await asyncio.to_thread(check_ocr, settings)
    if not readiness["available"]:
        raise HTTPException(503, readiness["message"])
    batch_id = uuid.uuid4()
    folder = batch_path(batch_id, settings)
    report = {
        "id": str(batch_id),
        "status": "pending",
        "created_at": datetime.now(UTC).isoformat(),
        "documents": [],
    }
    limit = settings.max_upload_mb * 1024 * 1024
    total = 0
    payloads = []
    for upload in arquivos:
        doc_id = str(uuid.uuid4())
        filename = Path((upload.filename or "documento.pdf").replace("\\", "/")).name[:300]
        content = await upload.read(limit + 1)
        total += len(content)
        if total > settings.extracta_max_batch_mb * 1024 * 1024:
            raise HTTPException(413, "Lote excede o limite total de tamanho")
        doc = {"id": doc_id, "filename": filename, "status": "pending"}
        if len(content) > limit:
            doc.update(status="failed", error="Arquivo excede o limite de tamanho")
        elif not content.startswith(b"%PDF-"):
            doc.update(status="failed", error="Arquivo sem assinatura PDF")
        else:
            try:
                await asyncio.to_thread(
                    validate_pdf,
                    content,
                    max_pages=settings.extracta_max_pages_per_document,
                    dpi=settings.extracta_ocr_dpi,
                    max_pixels=settings.extracta_max_render_pixels,
                )
                payloads.append((doc_id, content))
            except InvalidPdfError as exc:
                doc.update(status="failed", error=str(exc))
        report["documents"].append(doc)
    folder.mkdir(parents=True, exist_ok=True)
    for doc_id, content in payloads:
        await asyncio.to_thread((folder / f"{doc_id}.pdf").write_bytes, content)
    await storage.write_batch(report, settings)
    background_tasks.add_task(run_reserved, batch_id, settings, release)
    return report


@router.get("/lotes/{batch_id}")
async def get_batch(batch_id: uuid.UUID):
    try:
        settings = get_settings()
        report = with_review(await storage.read_batch(batch_id, settings))
        for doc in report["documents"]:
            doc["can_reprocess"] = (
                report["status"] in {"completed", "interrupted"}
                and doc["status"] in {"failed", "interrupted"}
                and doc.get("processing_attempts", 1 if doc.get("result") else 0)
                < settings.extracta_max_processing_attempts
                and (batch_path(batch_id, settings) / f"{doc['id']}.pdf").is_file()
            )
        return report
    except FileNotFoundError as exc:
        raise HTTPException(404, "Lote não encontrado") from exc


@router.get("/lotes")
async def history(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    q: Annotated[str, Query(max_length=120)] = "",
    document_status: Literal[
        "pending", "processing", "needs_review", "validated", "exported", "failed", "interrupted"
    ]
    | None = None,
):
    return await storage.list_batches(get_settings(), limit, offset, q, document_status)


@router.get("/documentos")
async def document_history(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    q: Annotated[str, Query(max_length=120)] = "",
    document_status: Literal[
        "pending", "processing", "needs_review", "validated", "exported", "failed", "interrupted"
    ]
    | None = None,
    created_from: date | None = None,
    created_to: date | None = None,
):
    if created_from and created_to and created_from > created_to:
        raise HTTPException(422, "A data inicial não pode ser posterior à data final")
    return await storage.list_documents(
        get_settings(), limit, offset, q, document_status, created_from, created_to
    )


@router.patch("/lotes/{batch_id}/documentos/{doc_id}")
async def correct_document(batch_id: uuid.UUID, doc_id: uuid.UUID, payload: DocumentCorrection):
    try:
        report = await storage.mutate_batch(
            batch_id,
            get_settings(),
            lambda report: correct(report, str(doc_id), payload),
        )
        return with_review(report)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Lote não encontrado") from exc


@router.post("/lotes/{batch_id}/documentos/{doc_id}/aprovar")
async def approve_document(batch_id: uuid.UUID, doc_id: uuid.UUID, payload: Approval):
    try:
        report = await storage.mutate_batch(
            batch_id,
            get_settings(),
            lambda report: approve(report, str(doc_id), payload),
        )
        return with_review(report)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Lote não encontrado") from exc


async def export_selected(
    batch_id: uuid.UUID,
    doc_id: uuid.UUID | None = None,
    export_format: Literal["xlsx", "csv"] = "xlsx",
):
    content = None

    def export(report):
        nonlocal content
        if report["status"] != "completed":
            raise HTTPException(409, "Aguarde o término do lote")
        documents = [find_document(report, str(doc_id))] if doc_id else report["documents"]
        if not documents or any(
            doc["status"] not in {"validated", "exported"} or not doc.get("approval")
            for doc in documents
        ):
            raise HTTPException(409, "Todos os documentos selecionados precisam ser aprovados")
        for doc in documents:
            audit(
                doc,
                "exported",
                doc["approval"]["reviewer"],
                f"Exportação final conferida em {export_format.upper()}",
            )
            doc["status"] = "exported"
        content = (
            generate_items_csv(documents)
            if export_format == "csv"
            else generate_batch_excel(report, documents)
        )

    try:
        await storage.mutate_batch(batch_id, get_settings(), export)
    except FileNotFoundError as exc:
        raise HTTPException(404, "Lote não encontrado") from exc
    media_type = (
        "text/csv; charset=utf-8"
        if export_format == "csv"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    filename = f"extracta_{doc_id or batch_id}.{export_format}"
    return Response(
        content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/lotes/{batch_id}/exportar")
async def export_batch(batch_id: uuid.UUID):
    return await export_selected(batch_id)


@router.post("/lotes/{batch_id}/exportar/csv")
async def export_batch_csv(batch_id: uuid.UUID):
    return await export_selected(batch_id, export_format="csv")


@router.post("/lotes/{batch_id}/documentos/{doc_id}/exportar")
async def export_document(batch_id: uuid.UUID, doc_id: uuid.UUID):
    return await export_selected(batch_id, doc_id)


@router.post("/lotes/{batch_id}/documentos/{doc_id}/exportar/csv")
async def export_document_csv(batch_id: uuid.UUID, doc_id: uuid.UUID):
    return await export_selected(batch_id, doc_id, export_format="csv")


@router.get("/lotes/{batch_id}/documentos/{doc_id}/arquivo")
async def original_document(batch_id: uuid.UUID, doc_id: uuid.UUID):
    settings = get_settings()
    report = await get_batch(batch_id)
    document = next((doc for doc in report["documents"] if doc["id"] == str(doc_id)), None)
    path = batch_path(batch_id, settings) / f"{doc_id}.pdf"
    if document is None or not path.is_file():
        raise HTTPException(404, "Documento não encontrado neste lote")
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=document["filename"],
        content_disposition_type="inline",
    )
