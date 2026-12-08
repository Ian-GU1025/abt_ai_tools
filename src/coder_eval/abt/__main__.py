"""Local paired experiments over Coder Eval."""

import argparse
import json
import sys
from pathlib import Path

from .manifest import prepare, replay, seal
from .report import report
from .runner import database, execute, register


def main():
    parser = argparse.ArgumentParser(prog="abt")
    subs = parser.add_subparsers(dest="action", required=True)
    pre = subs.add_parser("prepare")
    clone = subs.add_parser("replay")
    clone.add_argument("source", type=Path)
    clone.add_argument("directory", type=Path)
    pre.add_argument("manifest", type=Path)
    for cmd in ("run", "report", "serve", "cancel"):
        sub = subs.add_parser(cmd)
        sub.add_argument("directory", type=Path)
        if cmd == "run":
            sub.add_argument("--workers", type=int, default=2)
        if cmd == "serve":
            sub.add_argument("--port", type=int, default=8765)
    pre.add_argument("directory", type=Path)
    args = parser.parse_args()
    root = args.directory.resolve()
    if args.action == "replay":
        register(root, replay(args.source.resolve(), root))
    elif args.action == "prepare":
        study = prepare(args.manifest.resolve(), root)
        register(root, study)
        seal(root)
        print(json.dumps(study["diff"], ensure_ascii=False, indent=2))
    elif args.action == "run":
        if args.workers < 1:
            parser.error("--workers must be positive")
        execute(root, args.workers)
        with database(root) as db:
            statuses = dict(db.execute("SELECT status,count(*) FROM runs GROUP BY status"))
        print(statuses)
        return int(set(statuses) != {"finished"})
    elif args.action == "cancel":
        with database(root) as db:
            db.execute("UPDATE runs SET status='cancel_requested' WHERE status='running'")
            db.execute("UPDATE runs SET status='cancelled' WHERE status='queued'")
    elif args.action == "report":
        print(json.dumps(report(root), ensure_ascii=False, indent=2))
    else:
        from .web import serve

        serve(root, args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
