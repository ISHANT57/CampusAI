"""Create, list or revoke per-organization service keys (M-24).

    python scripts/create_service_key.py create --org sitare --name campusagent \
        --scopes search,documents:read
    python scripts/create_service_key.py list --org sitare
    python scripts/create_service_key.py revoke --prefix 1a2b3c4d

The same thing an org admin can do through /api/v1/service-keys, for an
operator with database access and no admin login (first setup). The key is
printed once; only its hash is stored. Put it in the agent's
KNOWLEDGE_BASE_API_KEY.
"""

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core import service_keys  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.models.organization import Organization  # noqa: E402
from app.models.service_key import ServiceKey  # noqa: E402
from app.services import audit_service  # noqa: E402


def _org(db, slug: str) -> Organization:
    org = db.query(Organization).filter(Organization.slug == slug).first()
    if org is None:
        sys.exit(f"no organization with slug {slug!r}")
    return org


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("create")
    c.add_argument("--org", required=True, help="organization slug")
    c.add_argument("--name", required=True)
    c.add_argument("--scopes", default=",".join(service_keys.SCOPES))
    ls = sub.add_parser("list")
    ls.add_argument("--org", required=True)
    r = sub.add_parser("revoke")
    r.add_argument("--prefix", required=True)
    args = parser.parse_args()

    db = SessionLocal()
    try:
        if args.command == "create":
            org = _org(db, args.org)
            try:
                scopes = service_keys.normalise_scopes([s.strip() for s in args.scopes.split(",") if s.strip()])
            except ValueError as e:
                sys.exit(str(e))
            raw, prefix, key_hash = service_keys.generate()
            key = ServiceKey(org_id=org.id, name=args.name, prefix=prefix, key_hash=key_hash, scopes=scopes)
            db.add(key)
            db.flush()
            audit_service.record(db, org_id=org.id, user_id=None, action="service_key.create",
                                 resource_type="service_key", resource_id=key.id,
                                 detail={"name": args.name, "prefix": prefix, "via": "script"})
            db.commit()
            print(raw)
            print(f"# org={org.slug} prefix={prefix} scopes={scopes}. Shown once; store it now.", file=sys.stderr)
            if org.chat_visibility != "public":
                print("# warning: this org's chat is not public, so the key will get 403 (M-06).", file=sys.stderr)
        elif args.command == "list":
            org = _org(db, args.org)
            for k in db.query(ServiceKey).filter(ServiceKey.org_id == org.id).order_by(ServiceKey.id):
                state = f"revoked {k.revoked_at:%Y-%m-%d}" if k.revoked_at else "active"
                print(f"{k.prefix}  {k.name:<24} {k.scopes:<28} {state}  last used {k.last_used_at or '-'}")
        else:
            key = db.query(ServiceKey).filter(ServiceKey.prefix == args.prefix).first()
            if key is None:
                sys.exit(f"no key with prefix {args.prefix!r}")
            if key.revoked_at is None:
                key.revoked_at = datetime.now(UTC)
                audit_service.record(db, org_id=key.org_id, user_id=None, action="service_key.revoke",
                                     resource_type="service_key", resource_id=key.id,
                                     detail={"prefix": key.prefix, "via": "script"})
                db.commit()
            print(f"revoked {key.prefix}")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
