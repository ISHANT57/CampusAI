# Backup and restore drill, 2026-12-11T15:28:16Z

Run by `deploy/scripts/drill.sh` on a throwaway stack (project `campusai-drill`).

| | |
|---|---|
| Postgres | campusbrain: 148 rows in 11 tables, campusagent: 13 rows in 3 tables |
| Qdrant | org_2: 137 points |
| Object storage | 7 objects, 109498 bytes |
| Backup size | 68168801 bytes |
| Backup time | 3.5 s |
| Restore time (stores empty → data back) | 3.9 s |
| Fingerprint before vs after | **identical** (every table's md5, every point's vector and payload, every object's sha256) |
| Read back through the API | 7 documents via `GET /api/v1/documents` with the drill's service key; 3 completed agent runs |

The disaster step was `docker compose down -v`: every volume deleted. Restore went into empty stores before the
apps started, so their start-up migrations found the schema already at head.
