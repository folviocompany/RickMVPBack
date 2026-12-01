import copy
import uuid

import httpx
import pytest

from app.core.config import Settings
from app.extracta import storage
from app.main import app
from tests.test_extracta_review import sample_report


@pytest.mark.asyncio
async def test_search_applies_to_same_document_before_pagination(tmp_path):
    settings = Settings(extracta_storage="local", extracta_results_dir=tmp_path)
    report = sample_report()
    first = report["documents"][0]
    first.update(filename="Loja Alfa.pdf", status="failed")
    second = copy.deepcopy(first)
    second.update(id=str(uuid.uuid4()), filename="Loja Beta.pdf", status="validated")
    second["result"]["orders"][0].update(order_number="51419", edi_order_number="2051419")
    report["documents"].append(second)
    await storage.write_batch(report, settings)
    assert len(await storage.list_batches(settings, 20, 0, "LOJA ALFA", "failed")) == 1
    assert await storage.list_batches(settings, 20, 0, "Loja Alfa", "validated") == []
    assert len(await storage.list_batches(settings, 20, 0, "2051419", "validated")) == 1
    assert await storage.list_batches(settings, 20, 0, "missing") == []
    assert await storage.list_batches(settings, 20, 0, "%' OR 1=1 --") == []
    assert await storage.list_batches(settings, 1, 1, "51419") == []
    rows = await storage.list_batches(settings, 20, 0, "51419")
    assert rows[0]["documents"][1]["order_numbers"] == ["51419"]


@pytest.mark.asyncio
async def test_search_rejects_unknown_status_and_oversized_query_before_database():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        assert (
            await client.get("/api/extracta/lotes", params={"document_status": "arbitrary"})
        ).status_code == 422
        assert (await client.get("/api/extracta/lotes", params={"q": "x" * 121})).status_code == 422
