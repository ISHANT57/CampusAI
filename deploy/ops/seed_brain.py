"""Drill data for CampusBrain (M-37). Runs INSIDE the brain container:

    docker compose ... cp campusbrain/resources brain:/tmp/resources
    docker compose ... exec -T brain python - < deploy/ops/seed_brain.py

Indexes the committed corpus into a new org through the production extract,
clean and chunk code (no embedding call), gives every chunk a deterministic
stand-in vector in Qdrant (no key needed), stores each source file in the
bucket, and creates a read-only service key. Prints the key last, as
SERVICE_KEY=<key>, so the drill can read the data back through the API.
"""

import hashlib
import struct
import sys
from pathlib import Path

sys.path.insert(0, "/app")
sys.path.insert(0, "/app/scripts")

import eval_retrieval  # noqa: E402

from app.core import service_keys  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.infrastructure import storage  # noqa: E402
from app.models.document import Document  # noqa: E402
from app.models.organization import Organization  # noqa: E402
from app.models.service_key import ServiceKey  # noqa: E402
from app.repositories import vector_repository  # noqa: E402


def vector(seed: int, dim: int) -> list[float]:
    out, block = [], 0
    while len(out) < dim:
        digest = hashlib.sha256(f"{seed}:{block}".encode()).digest()
        out += [v / 2**32 - 0.5 for v in struct.unpack("<8I", digest)]
        block += 1
    return out[:dim]


corpus = Path("/tmp/resources")
db = SessionLocal()
org_id = eval_retrieval.make_org(db, "drill")
org = db.get(Organization, org_id)
org.chat_visibility = "public"          # a service key is refused for a private org (M-06)
db.commit()

chunks = eval_retrieval.index_corpus(db, org_id, corpus, embed=False)
vector_repository.upsert_chunks(org_id, [
    {"chunk_id": c.id, "vector": vector(c.id, settings.embedding_dim),
     "payload": {"org_id": org_id, "document_id": c.document_id, "chunk_index": c.chunk_index}}
    for c in chunks])
docs = db.query(Document).filter(Document.org_id == org_id).all()
for d in docs:
    storage.put_object(d.storage_key, (corpus / d.filename).read_bytes(), "text/markdown")

raw, prefix, key_hash = service_keys.generate()
db.add(ServiceKey(org_id=org_id, name="drill", prefix=prefix, key_hash=key_hash,
                  scopes=service_keys.normalise_scopes([service_keys.SEARCH, service_keys.DOCUMENTS_READ])))
db.commit()
print(f"seeded org {org_id}: {len(docs)} documents, {len(chunks)} chunks and vectors, {len(docs)} objects")
print(f"SERVICE_KEY={raw}")
