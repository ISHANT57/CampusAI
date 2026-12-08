"""Show or change who may chat with an organization's knowledge base (M-06).

    python scripts/set_chat_visibility.py                     # list every org
    python scripts/set_chat_visibility.py sitare public       # preview
    python scripts/set_chat_visibility.py sitare public --yes # apply

  public         anyone with the URL can ask questions; the agent's service
                 key may read this org's documents too
  authenticated  only signed-in users of this org; the service key is refused

Opening an org to the public is an exposure decision: every document in that
org becomes answerable (and quotable) by anyone on the internet. That is why
this previews by default.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.database import SessionLocal  # noqa: E402
from app.core.dependencies import CHAT_AUTHENTICATED, CHAT_PUBLIC  # noqa: E402
from app.models.document import Document  # noqa: E402
from app.models.organization import Organization  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("slug", nargs="?", help="organization slug")
    parser.add_argument("visibility", nargs="?", choices=[CHAT_PUBLIC, CHAT_AUTHENTICATED])
    parser.add_argument("--yes", action="store_true", help="apply (previews by default)")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        if args.slug is None:
            for org in db.query(Organization).order_by(Organization.id):
                print(f"{org.id:>4}  {org.slug:<24} {org.chat_visibility}")
            return 0
        if args.visibility is None:
            parser.error("give a visibility: public or authenticated")

        org = db.query(Organization).filter(Organization.slug == args.slug).first()
        if org is None:
            print(f"error: no organization with slug {args.slug!r}", file=sys.stderr)
            return 2
        docs = db.query(Document).filter(Document.org_id == org.id).count()
        print(f"{org.slug}: {org.chat_visibility} -> {args.visibility} ({docs} document(s) affected)")
        if not args.yes:
            print("Preview only. Re-run with --yes to apply.")
            return 0
        org.chat_visibility = args.visibility
        db.commit()
        print("Applied.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
