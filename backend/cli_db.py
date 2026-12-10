"""`db`: inspect the service's SQLite stores and, deliberately, move a damaged one aside.

`db check` never changes anything. `db quarantine` moves a store and its sidecar files aside (they are kept, never deleted), so
the service can start a fresh one; it needs --yes, refuses a healthy store without --force, and leaves a JSON audit note."""
import json
import os
import sys
import time
from pathlib import Path

EXIT_OK, EXIT_ERROR, EXIT_DAMAGED = 0, 1, 2


def default_stores(environ=None) -> list:
    """The configured or default stores, as (path, kind): "secure" ones fail closed, "disposable" ones are rebuilt."""
    from backend.runtime.isolated_execution import _service_paths

    env = os.environ if environ is None else environ
    keys_db, rate_dbs, slots = _service_paths(env)
    governance = env.get("NOTEBOOK2API_GOVERNANCE_DATABASE_PATH") or "data/notebook2api.db"
    stores = [(governance, "secure"), (keys_db, "secure")]
    stores += [(p, "disposable") for p in rate_dbs]
    if slots:
        stores.append((os.path.join(slots, "leases.db"), "disposable"))
    return stores


def run(args, out=None) -> int:
    from backend.persistence import sqlite_integrity as si

    out = out or sys.stdout
    if args.db_command == "check":
        targets = [(p, "unknown") for p in args.paths] or default_stores()
        report = [{"store": Path(p).name, "kind": kind, **si.inspect_database(p)} for p, kind in targets]
        if args.json:
            print(json.dumps(report, indent=2), file=out)
        else:
            for row in report:
                detail = f" ({'; '.join(row['problems'])})" if row["problems"] else ""
                print(f"{row['state']:<17} {row['store']} [{row['kind']}]{detail}", file=out)
        return EXIT_DAMAGED if any(r["state"] in ("corrupt", "missing_after_use", "empty_after_use") for r in report) else EXIT_OK
    if args.db_command == "quarantine":
        path = Path(args.path)
        state = si.inspect_database(path)["state"]
        files = [p.name for p in si._files(path)]
        if not files:
            print(f"{path.name}: nothing to quarantine", file=out)
            return EXIT_OK
        if state in ("ok", "busy") and not args.force:
            print(f"{path.name} is {state}: refusing to move a working store aside (use --force to do it anyway)", file=sys.stderr)
            return EXIT_ERROR
        print(f"{'Would move' if args.dry_run else 'Moving'} aside: {', '.join(files)}", file=out)
        if args.dry_run:
            return EXIT_OK
        if not args.yes:
            print("Quarantine changes what the service will start with. Re-run with --yes to confirm.", file=sys.stderr)
            return EXIT_ERROR
        target = si.quarantine(path)
        note = Path(str(target) + ".audit.json")
        fd = os.open(note, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "store": path.name, "state_before": state,
                       "files": files, "operator_uid": os.getuid() if hasattr(os, "getuid") else None, "forced": bool(args.force)}, handle)
        print(f"Quarantined as {target.name}; restart the service to create a fresh store (or restore a backup).", file=out)
        return EXIT_OK
    return EXIT_ERROR
