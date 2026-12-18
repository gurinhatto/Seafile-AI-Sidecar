"""Command line: python -m memories <command>

  api            run the HTTP API (uvicorn)
  worker         run the background worker
  curator        run the language-model curator (captions, story titles, album names)
  migrate        create or upgrade the database
  backup         write a database backup now
  stories        build stories:  stories <user-email> [YYYY-MM-DD]
  recluster      re-cluster faces: recluster <user-email>
  render         render one requested story video: render <story-id> (the worker starts it)
  import         run one OneDrive import: import <run-id> (the worker starts it)
"""

from __future__ import annotations

import os
import sys
from datetime import date


def _user_id(conn, email: str) -> int:
    row = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
    if row is None:
        sys.exit(f"no user {email}; they must sign in once first")
    return row["id"]


def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else "help"
    from .logs import setup

    setup("worker" if cmd == "render" else "import" if cmd == "import" else cmd if cmd in ("api", "worker", "curator") else "cmd")
    if cmd == "api":
        import uvicorn

        from .db import migrate

        migrate()
        uvicorn.run(
            "memories.api.app:app",
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "8000")),
            workers=int(os.environ.get("API_WORKERS", "1")),
            proxy_headers=True,
            forwarded_allow_ips="*",
            access_log=False,  # its lines include query strings; memories.api.requestlog logs calls instead
            log_config=None,   # keep the format set above
        )
    elif cmd == "worker":
        from .db import migrate
        from .worker import main as worker_main

        migrate()
        worker_main()
    elif cmd == "curator":
        from .curator.service import main as curator_main
        from .db import migrate

        migrate()
        curator_main()
    elif cmd == "migrate":
        from .db import migrate

        migrate()
    elif cmd == "backup":
        from .config import get_settings
        from .ops import backup

        print(backup(get_settings()))
    elif cmd == "stories":
        from .db import connect
        from .stories.builder import build_stories

        conn = connect()
        d = date.fromisoformat(argv[2]) if len(argv) > 2 else date.today()
        for sid in build_stories(conn, _user_id(conn, argv[1]), d):
            row = conn.execute("SELECT type, title FROM stories WHERE id = ?", (sid,)).fetchone()
            print(sid, row["type"], row["title"])
    elif cmd == "recluster":
        from .ai.people import recluster
        from .config import get_settings
        from .db import connect

        conn = connect()
        print(recluster(conn, _user_id(conn, argv[1]), get_settings().face_assign_similarity))
    elif cmd == "import":
        from .importer import main as import_main

        sys.exit(import_main(int(argv[1])))
    elif cmd == "render":
        from .config import get_settings
        from .db import connect
        from .stories.render import run_render

        sys.exit(0 if run_render(connect(), get_settings(), argv[1]) == "done" else 1)
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
