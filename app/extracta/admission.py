"""Admission control for the documented single-process local worker."""

from fastapi import HTTPException

_admitted = 0


def reserve(settings):
    global _admitted
    # Called on the event loop without yielding: checking and incrementing are atomic here.
    if _admitted >= settings.extracta_max_queued_batches:
        raise HTTPException(
            429, "Fila local cheia. Aguarde um lote terminar", headers={"Retry-After": "10"}
        )
    _admitted += 1
    released = False

    def release():
        nonlocal released
        global _admitted
        if not released:
            _admitted -= 1
            released = True

    return release


async def run_reserved(batch_id, settings, release):
    from app.extracta.batches import run_batch

    try:
        await run_batch(batch_id, settings)
    finally:
        release()
