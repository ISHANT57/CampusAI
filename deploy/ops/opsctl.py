"""Backup, restore and verification for the CampusAI platform (M-37).

Runs in the `ops` container (deploy/compose.yaml, profile "ops"), which has
pg_dump 16, curl and boto3, and reaches every store on the compose network.

    bucket                      create the documents bucket if it is missing
    fingerprint OUT.json        what is stored now, as checksums (no data)
    backup DIR                  Postgres dumps, Qdrant snapshots, every object
    restore DIR                 put a backup back into EMPTY stores
    compare A.json B.json       exit 1 unless two fingerprints are identical

A fingerprint is per table (row count and an md5 over every row, ordered),
per Qdrant collection (point count and a hash over ids, vectors and
payloads), and per bucket (object count and a hash over key, size and
sha256 of content). Restoring is proven by fingerprint(before) ==
fingerprint(after), not by a row count.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

DATABASES = [d for d in os.environ.get("DATABASES", "campusbrain,campusagent").split(",") if d]
QDRANT = os.environ.get("QDRANT_URL", "http://qdrant:6333").rstrip("/")
BUCKET = os.environ.get("S3_BUCKET", "documents")


def log(msg: str) -> None:
    print(f"[ops] {msg}", flush=True)


# --- clients ---------------------------------------------------------------------

def s3():
    import boto3
    from botocore.config import Config

    return boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT"], region_name="us-east-1",
                        aws_access_key_id=os.environ["S3_ACCESS_KEY"],
                        aws_secret_access_key=os.environ["S3_SECRET_KEY"],
                        config=Config(s3={"addressing_style": "path"}, signature_version="s3v4"))


def qdrant(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{QDRANT}{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read() or b"{}")


def psql(db: str, sql: str) -> str:
    out = subprocess.run(["psql", "-X", "-At", "-v", "ON_ERROR_STOP=1", "-d", db, "-c", sql],
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


def wait_ready(timeout: float = 120) -> None:
    deadline = time.time() + timeout
    while True:
        try:
            for db in DATABASES:
                psql(db, "SELECT 1")
            qdrant("GET", "/collections")
            s3().list_buckets()
            return
        except Exception as e:  # noqa: BLE001 - retried until the deadline
            if time.time() > deadline:
                raise SystemExit(f"stores not ready after {timeout:.0f}s: {e}") from e
            time.sleep(2)


# --- fingerprint -----------------------------------------------------------------

def _tables(db: str) -> list[str]:
    rows = psql(db, "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
    return [r for r in rows.splitlines() if r]


def fingerprint_postgres() -> dict:
    out: dict = {}
    for db in DATABASES:
        tables = {}
        for t in _tables(db):
            row = psql(db, f'SELECT count(*), coalesce(md5(string_agg(x::text, \'|\' ORDER BY x::text)), \'\') '
                           f'FROM "{t}" x')
            count, digest = row.split("|", 1)
            tables[t] = {"rows": int(count), "md5": digest}
        out[db] = tables
    return out


def _collections() -> list[str]:
    return sorted(c["name"] for c in qdrant("GET", "/collections")["result"]["collections"])


def fingerprint_qdrant() -> dict:
    out = {}
    for name in _collections():
        h, count, offset = hashlib.sha256(), 0, None
        points = []
        while True:
            body = {"limit": 256, "with_payload": True, "with_vector": True}
            if offset is not None:
                body["offset"] = offset
            res = qdrant("POST", f"/collections/{name}/points/scroll", body)["result"]
            points.extend(res["points"])
            offset = res.get("next_page_offset")
            if offset is None:
                break
        for p in sorted(points, key=lambda p: str(p["id"])):
            vector = [round(v, 5) for v in (p.get("vector") or [])]
            h.update(json.dumps([p["id"], vector, p.get("payload")], sort_keys=True).encode())
            count += 1
        out[name] = {"points": count, "sha256": h.hexdigest()}
    return out


def _objects(client) -> list[dict]:
    keys, token = [], None
    while True:
        kw = {"Bucket": BUCKET, **({"ContinuationToken": token} if token else {})}
        page = client.list_objects_v2(**kw)
        keys += page.get("Contents", [])
        if not page.get("IsTruncated"):
            return keys
        token = page["NextContinuationToken"]


def fingerprint_objects() -> dict:
    client = s3()
    try:
        objects = _objects(client)
    except client.exceptions.NoSuchBucket:
        return {"bucket": BUCKET, "exists": False}
    h = hashlib.sha256()
    total = 0
    for o in sorted(objects, key=lambda o: o["Key"]):
        body = client.get_object(Bucket=BUCKET, Key=o["Key"])["Body"].read()
        total += len(body)
        h.update(f"{o['Key']}\0{len(body)}\0{hashlib.sha256(body).hexdigest()}\n".encode())
    return {"bucket": BUCKET, "exists": True, "objects": len(objects), "bytes": total, "sha256": h.hexdigest()}


def fingerprint() -> dict:
    return {"postgres": fingerprint_postgres(), "qdrant": fingerprint_qdrant(), "objects": fingerprint_objects()}


# --- backup / restore ------------------------------------------------------------

def ensure_bucket() -> None:
    client = s3()
    try:
        client.head_bucket(Bucket=BUCKET)
    except Exception:  # noqa: BLE001 - missing (or unreadable): try to create
        client.create_bucket(Bucket=BUCKET)
        log(f"created bucket {BUCKET}")


def backup(dest: Path) -> dict:
    t0 = time.time()
    (dest / "postgres").mkdir(parents=True, exist_ok=True)
    (dest / "qdrant").mkdir(exist_ok=True)
    (dest / "objects").mkdir(exist_ok=True)
    for db in DATABASES:
        subprocess.run(["pg_dump", "-Fc", "--no-owner", "-d", db, "-f", str(dest / "postgres" / f"{db}.dump")],
                       check=True)
        log(f"postgres {db}: dumped")
    for name in _collections():
        snap = qdrant("POST", f"/collections/{name}/snapshots?wait=true")["result"]["name"]
        target = dest / "qdrant" / f"{name}.snapshot"
        urllib.request.urlretrieve(f"{QDRANT}/collections/{name}/snapshots/{snap}", target)
        qdrant("DELETE", f"/collections/{name}/snapshots/{snap}")   # keep the server's disk clean
        log(f"qdrant {name}: snapshot {target.stat().st_size} bytes")
    client = s3()
    count = 0
    for o in _objects(client):
        target = dest / "objects" / o["Key"]
        target.parent.mkdir(parents=True, exist_ok=True)
        client.download_file(BUCKET, o["Key"], str(target))
        count += 1
    log(f"objects: {count} downloaded")
    manifest = {"created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "seconds": round(time.time() - t0, 2), "databases": DATABASES, "bucket": BUCKET,
                "fingerprint": fingerprint()}
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    size = sum(p.stat().st_size for p in dest.rglob("*") if p.is_file())
    log(f"backup complete: {dest} ({size} bytes, {manifest['seconds']} s)")
    return manifest


def restore(src: Path) -> float:
    """Into EMPTY stores: a fresh stack before the apps start (they would
    otherwise migrate an empty schema first). Refuses non-empty targets."""
    t0 = time.time()
    manifest = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
    for db in manifest["databases"]:
        if _tables(db):
            raise SystemExit(f"refusing to restore: database {db} is not empty")
    if _collections():
        raise SystemExit("refusing to restore: Qdrant already has collections")
    for db in manifest["databases"]:
        subprocess.run(["pg_restore", "--no-owner", "--exit-on-error", "-d", db,
                        str(src / "postgres" / f"{db}.dump")], check=True)
        log(f"postgres {db}: restored")
    for snap in sorted((src / "qdrant").glob("*.snapshot")):
        name = snap.stem
        subprocess.run(["curl", "-sS", "--fail", "-X", "POST",
                        f"{QDRANT}/collections/{name}/snapshots/upload?priority=snapshot&wait=true",
                        "-F", f"snapshot=@{snap}"], check=True, stdout=subprocess.DEVNULL)
        log(f"qdrant {name}: restored")
    ensure_bucket()
    client = s3()
    objects = [p for p in (src / "objects").rglob("*") if p.is_file()]
    for p in objects:
        client.upload_file(str(p), manifest["bucket"], p.relative_to(src / "objects").as_posix())
    log(f"objects: {len(objects)} uploaded")
    seconds = round(time.time() - t0, 2)
    log(f"restore complete in {seconds} s")
    return seconds


def compare(a: dict, b: dict) -> list[str]:
    diffs = []

    def walk(x, y, path):
        if isinstance(x, dict) and isinstance(y, dict):
            for k in sorted(set(x) | set(y)):
                walk(x.get(k), y.get(k), f"{path}.{k}" if path else k)
        elif x != y:
            diffs.append(f"{path}: {x!r} != {y!r}")

    walk(a, b, "")
    return diffs


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, args = argv[0], argv[1:]
    if cmd in ("bucket", "fingerprint", "backup", "restore"):
        wait_ready()
    if cmd == "bucket":
        ensure_bucket()
    elif cmd == "fingerprint":
        fp = fingerprint()
        Path(args[0]).write_text(json.dumps(fp, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        log(f"fingerprint written to {args[0]}")
    elif cmd == "backup":
        backup(Path(args[0]))
    elif cmd == "restore":
        seconds = restore(Path(args[0]))
        Path(args[0], "restore-seconds.txt").write_text(f"{seconds}\n", encoding="utf-8")
    elif cmd == "compare":
        a, b = (json.loads(Path(p).read_text(encoding="utf-8")) for p in args[:2])
        diffs = compare(a, b)
        for d in diffs:
            log(f"DIFF {d}")
        log("identical" if not diffs else f"{len(diffs)} difference(s)")
        return 1 if diffs else 0
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
