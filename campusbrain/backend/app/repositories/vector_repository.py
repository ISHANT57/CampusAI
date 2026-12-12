# pyrefly: ignore [missing-import]
from app.infrastructure import vector_store


def upsert_chunks(org_id: int, points: list[dict]) -> None:
    """points: [{"chunk_id": int, "vector": list[float], "payload": dict}, ...].
    Uses chunk_id as the point id, so re-processing a document updates existing
    points rather than duplicating them."""
    vector_store.upsert(org_id, points)


def delete_points(org_id: int, point_ids: list[int]) -> None:
    """Drop specific vectors by id. Callers pass chunk ids, which ARE the point
    ids (see upsert_chunks)."""
    vector_store.delete_points(org_id, point_ids)
