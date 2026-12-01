from io import BytesIO
from types import SimpleNamespace

import httpx
import pymupdf
import pytest
from fastapi import BackgroundTasks, FastAPI, HTTPException
from openpyxl import load_workbook

from app.api import extracta, processing
from app.core import security
from app.core.config import Settings
from app.core.security import LocalSecurityMiddleware
from app.extracta.admission import reserve
from app.extracta.review import with_review
from app.main import app
from app.services.excel import generate_order_excel
from app.services.pdf import InvalidPdfError, validate_pdf
from tests.pdf_factory import MemoryUpload, make_pdf
from tests.test_extracta_review import sample_report


@pytest.mark.asyncio
async def test_remote_connections_and_spoofed_hosts_cannot_reach_api():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("192.0.2.20", 1234)),
        base_url="http://localhost",
    ) as client:
        response = await client.get("/health", headers={"X-Forwarded-For": "127.0.0.1"})
        assert response.status_code == 403
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        assert (
            await client.get("/health", headers={"Host": "attacker.example"})
        ).status_code == 400
        assert (
            await client.post("/api/extracta/lotes", headers={"Origin": "https://attacker.example"})
        ).status_code == 403
        response = await client.get("/health")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-request-id"]


@pytest.mark.asyncio
async def test_body_limits_cover_content_length_and_streamed_multipart(monkeypatch):
    monkeypatch.setattr(security, "get_settings", lambda: Settings(max_request_mb=1))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        response = await client.post("/api/extracta/lotes", headers={"Content-Length": "999999999"})
        assert response.status_code == 413

        async def chunks():
            yield (
                b'--security\r\nContent-Disposition: form-data; name="arquivos"; '
                b'filename="a.pdf"\r\nContent-Type: application/pdf\r\n\r\n'
            )
            yield b"x" * (1024 * 1024 + 1)
            yield b"\r\n--security--\r\n"

        response = await client.post(
            "/api/extracta/lotes",
            content=chunks(),
            headers={"Content-Type": "multipart/form-data; boundary=security"},
        )
        assert response.status_code == 413, response.text


def test_render_bomb_and_encrypted_pdf_are_rejected_without_rendering():
    with pymupdf.open() as doc:
        doc.new_page(width=100000, height=100000)
        with pytest.raises(InvalidPdfError, match="renderização"):
            validate_pdf(doc.tobytes())
    with pymupdf.open() as doc:
        doc.new_page()
        encrypted = doc.tobytes(
            encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="secret"
        )
    with pytest.raises(InvalidPdfError, match="senha"):
        validate_pdf(encrypted)


def test_queue_is_bounded_and_release_is_idempotent():
    settings = Settings(extracta_max_queued_batches=1)
    release = reserve(settings)
    try:
        with pytest.raises(HTTPException) as exc:
            reserve(settings)
        assert exc.value.status_code == 429
    finally:
        release()
        release()
    reserve(settings)()


@pytest.mark.asyncio
async def test_batch_total_limit_rejects_before_creating_storage(tmp_path, monkeypatch):
    settings = Settings(
        extracta_storage="local", extracta_results_dir=tmp_path, extracta_max_batch_mb=1
    )
    monkeypatch.setattr(extracta, "get_settings", lambda: settings)
    monkeypatch.setattr(extracta, "check_ocr", lambda _: {"available": True})
    content = make_pdf("test") + b" " * 700000
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        response = await client.post(
            "/api/extracta/lotes",
            files=[("arquivos", ("a.pdf", content)), ("arquivos", ("b.pdf", content))],
        )
    assert response.status_code == 413
    assert not list(tmp_path.iterdir())
    reserve(Settings(extracta_max_queued_batches=1))()


@pytest.mark.asyncio
async def test_legacy_cannot_bypass_external_ai_permission(monkeypatch):
    monkeypatch.setattr(
        processing, "get_settings", lambda: Settings(extracta_allow_external_ai=False)
    )
    upload = MemoryUpload("order.pdf", make_pdf("test"))
    with pytest.raises(HTTPException) as exc:
        await processing.create_process(BackgroundTasks(), upload, None)
    assert exc.value.status_code == 403


def test_legacy_excel_treats_document_text_as_literals():
    item = SimpleNamespace(
        codigo_original="=1+2",
        codigo_industria=None,
        descricao_produto='=HYPERLINK("bad")',
        embalagem_cx=None,
        quantidade=2,
        valor_unitario=5,
        valor_total=None,
        observacao="+command",
        mapeado=False,
    )
    book = load_workbook(BytesIO(generate_order_excel(SimpleNamespace(itens=[item]))))
    assert book["Pedido"]["A2"].data_type == "s"
    assert book["Pedido"]["C2"].data_type == "s"
    assert book["Pedido"]["H2"].data_type == "s"
    assert book["Pedido"]["G2"].value == 10


@pytest.mark.asyncio
async def test_errors_do_not_leak_secrets_or_stack_traces(caplog):
    isolated = FastAPI()
    isolated.add_middleware(LocalSecurityMiddleware)

    @isolated.get("/failure")
    def failure():
        raise RuntimeError("SECRET-KEY and private document text")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=isolated), base_url="http://localhost"
    ) as client:
        response = await client.get("/failure")
    assert response.status_code == 500
    assert "SECRET-KEY" not in response.text
    assert "SECRET-KEY" not in caplog.text
    assert response.headers["x-request-id"] in caplog.text


def test_api_view_excludes_internal_snapshots_without_erasing_audit_source():
    report = sample_report()
    stored = report["documents"][0]
    stored["recovery_cache"] = {"internal": "private"}
    stored["extraction_result"] = {"private": "original"}
    view = with_review(report)
    assert "recovery_cache" not in view["documents"][0]
    assert "extraction_result" not in view["documents"][0]
    assert stored["extraction_result"]["private"] == "original"
