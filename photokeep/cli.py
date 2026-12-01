import argparse
import getpass
import json
import os
import sqlite3
import sys
import webbrowser
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from photokeep import (
    __version__,
    appcopy,
    events,
    importer,
    media,
    migrate_v0,
    pinlock,
    server,
    status,
    sync,
    verify,
    zipscan,
)
from photokeep.adapters import folder, takeout
from photokeep.cache import Cache
from photokeep.events import LogCorrupt, read_all
from photokeep.fsops import CopyError, apply_layout, plan_layout, scan
from photokeep.library import (
    LibraryError,
    init_copy,
    init_library,
    locked,
    open_library,
)
from photokeep.state import fold

# Subcommand handlers by name; build_parser gives each its subparser, with the docstring as help.
COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {}
# Optional per-command argument definitions, keyed like COMMANDS.
ARGUMENTS: dict[str, Callable[[argparse.ArgumentParser], None]] = {}
# Source listers by adapter name: each gives (candidates, provider files to keep) for importer.run.
ADAPTERS = {"takeout": takeout.list, "folder": folder.list}


def _cache_db_error(e: sqlite3.Error) -> int:
    print(f"photokeep: cache database error ({e}); cache/ holds only rebuildable data and can be deleted",
          file=sys.stderr)
    return 1


def _init_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("path", type=Path)
    p.add_argument("--name", required=True, help="name of this copy")
    p.add_argument("--copy-of", type=Path, metavar="PATH", help="join the library at PATH as another copy")


def cmd_init(args: argparse.Namespace) -> int:
    """Create a library, or a new copy of an existing one."""
    try:
        of = open_library(args.copy_of) if args.copy_of else None
        lib = init_copy(args.path, args.name, of=of) if of else init_library(args.path, args.name)
        appcopy.install(lib)
        # A drive that is not mounted leaves its mount point on the laptop's disk: the "copy" would die with it.
        if of and os.stat(lib.root).st_dev == os.stat(of.root).st_dev:
            print(f"photokeep: warning: {lib.root} is on the same disk as {of.root}, so it is no backup of it; "
                  "is the drive mounted?", file=sys.stderr)
    except (LibraryError, OSError) as e:
        print(f"photokeep: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"root": str(lib.root), "library_id": lib.library_id, "copy_id": lib.copy_id}))
    else:
        print(f"root: {lib.root}\nlibrary id: {lib.library_id}\ncopy id: {lib.copy_id}")
    return 0


COMMANDS["init"] = cmd_init
ARGUMENTS["init"] = _init_args


def _sync_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("a", type=Path, help="a copy of the library")
    p.add_argument("b", type=Path, help="another copy of the same library")
    p.add_argument("--yes", action="store_true", help="carry out the sync; without it only the plan is shown")
    p.add_argument("--update-app", action="store_true", help="with --yes, also copy the newer app/ over the older")


def _counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{n} {what}" for what, n in counts.items())


def _some(names: list[str], shown: int = 3) -> str:
    """A count, then the first few names; the full list is in --json."""
    if not names:
        return "0"
    return f"{len(names)} ({', '.join(names[:shown])}{', ...' if len(names) > shown else ''})"


def _app_text(app: dict, dry_run: bool, update_app: bool) -> str:
    text, way = f"app: a {app['a'] or 'none'}, b {app['b'] or 'none'}", app["direction"]
    if not way:
        return text
    if not update_app:
        return f"{text}; add --update-app to copy {way}"
    return f"{text}; --yes copies {way}" if dry_run else f"{text}; copied {way}"


def _sync_text(s: dict, dry_run: bool, update_app: bool) -> str:
    bad = [f"{b['side']}:{b['path']}" for b in s["bad_sources"]]
    failed = [f"{f['side']}:{f['path']}: {f['reason']}" for f in s["failed"]]
    lines = [
        f"logs: {len(s['logs'])} files, {sum(size for *_, size in s['logs'])} bytes",
        f"files: {s['copy_a_to_b']} a->b, {s['copy_b_to_a']} b->a",
        f"bytes: {s['bytes_a_to_b']} a->b, {s['bytes_b_to_a']} b->a",
        f"purges: {_some([p['item'][:12] for p in s['new_purges']])}",
        f"layout a: {_counts(s['layout_a'])}",
        f"layout b: {_counts(s['layout_b'])}",
        f"sources: {s['sources']['a_to_b']} a->b, {s['sources']['b_to_a']} b->a, "
        f"sources conflicts: {_some(s['sources']['conflicts'])}",
        f"missing on both: {s['missing_both']}",
        f"bad sources: {_some(bad)}",
        f"failed: {_some(failed)}",
        _app_text(s["app"], dry_run, update_app),
        f"conflicts: {s['conflicts']}",
    ]
    if s["pending"]:
        lines += [f"pending {side}: {_counts(counts)}" for side, counts in s["pending"].items()]
    if dry_run:
        lines.append("dry run: nothing changed; add --yes to sync")
    return "\n".join(lines)


def cmd_sync(args: argparse.Namespace) -> int:
    """Sync two copies both ways (shows the plan only, unless --yes)."""
    try:
        a, b = open_library(args.a), open_library(args.b)
        now = datetime.now(UTC)
        result = sync.run(a, b, now, update_app=args.update_app) if args.yes else sync.plan(a, b, now)
    except (LibraryError, LogCorrupt, CopyError, OSError) as e:
        print(f"photokeep: {e}", file=sys.stderr)
        return 1
    except sqlite3.Error as e:
        return _cache_db_error(e)
    summary = result.summary()
    print(json.dumps(summary) if args.json else _sync_text(summary, not args.yes, args.update_app))
    # Exit 2: sync finished, but the copies could not be made whole and the owner has to look.
    problems = (summary["conflicts"], summary["missing_both"], summary["bad_sources"], summary["sources"]["conflicts"],
                summary["failed"])
    return 2 if any(problems) else 0


COMMANDS["sync"] = cmd_sync
ARGUMENTS["sync"] = _sync_args


def _copy_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument("copy", type=Path, help="a copy of the library")


def _verify_args(p: argparse.ArgumentParser) -> None:
    _copy_arg(p)
    p.add_argument("--sample", type=int, metavar="N", help="rehash only N random files")


def _verify_lines(r: verify.VerifyReport) -> list[str]:
    return [f"checked: {r.checked}", f"missing: {_some(r.missing)}", f"corrupt: {_some(r.corrupt)}",
            f"untracked: {_some(r.untracked)}"]


def _verify_text(r: verify.VerifyReport) -> str:
    return "\n".join(_verify_lines(r) + ["ok" if r.ok else "not ok"])


def _repair_text(r: verify.RepairReport) -> str:
    lines = [f"{'to restore' if r.dry_run else 'restored'}: {_some(r.restore)}",
             f"no good copy in the other copy: {_some(r.no_source)}",
             f"failed: {_some([f'{path}: {reason}' for path, reason in r.failed])}"]
    if r.quarantine:
        lines.append(f"corrupt files kept in: {r.quarantine}")
    lines += _verify_lines(r.after) + ["ok" if r.ok else "not ok"]
    if r.dry_run:
        lines.append("dry run: nothing changed; run again without --dry-run to repair")
    return "\n".join(lines)


def _report(args: argparse.Namespace, r: verify.VerifyReport | verify.RepairReport) -> int:
    text = _verify_text(r) if isinstance(r, verify.VerifyReport) else _repair_text(r)
    print(json.dumps(r.to_json()) if args.json else text)
    return 0 if r.ok else 2


def cmd_verify(args: argparse.Namespace) -> int:
    """Rehash a copy's files against the log (exit 2 when something is wrong)."""
    try:
        return _report(args, verify.verify(open_library(args.copy), sample=args.sample))
    except (LibraryError, LogCorrupt, OSError) as e:
        print(f"photokeep: {e}", file=sys.stderr)
        return 1
    except sqlite3.Error as e:
        return _cache_db_error(e)


def _repair_args(p: argparse.ArgumentParser) -> None:
    _copy_arg(p)
    p.add_argument("--from", dest="source", type=Path, required=True, metavar="COPY", help="the copy to restore from")
    p.add_argument("--dry-run", action="store_true", help="show what would be restored; change nothing")


def cmd_repair(args: argparse.Namespace) -> int:
    """Restore a copy's bad or missing files from another copy (exit 2 when some stay bad)."""
    try:
        return _report(args, verify.repair(open_library(args.copy), open_library(args.source), args.dry_run))
    except (LibraryError, LogCorrupt, CopyError, OSError) as e:
        print(f"photokeep: {e}", file=sys.stderr)
        return 1
    except sqlite3.Error as e:
        return _cache_db_error(e)


def cmd_status(args: argparse.Namespace) -> int:
    """Summarize a copy: items, size and known copies."""
    try:
        s = status.status(open_library(args.copy))
    except (LibraryError, LogCorrupt, OSError) as e:
        print(f"photokeep: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(s))
    else:
        names = ", ".join(f"{n} ({c[:8]})" for c, n in s["copies"].items())
        print(f"copy: {s['copy_name']} ({s['copy_id'][:8]}) of library {s['library_id'][:8]}\n"
              f"items: {s['items_live']} live, {s['items_trashed']} trashed; {s['bytes_live']} bytes live\n"
              f"copies: {names}\nlast event: {s['last_event_ts'] or 'none'}")
    return 0


def _cache_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("action", choices=["refresh"])
    _copy_arg(p)
    p.add_argument("--no-render", action="store_true", help="rebuild the index only; render no thumbnails")


def cmd_cache(args: argparse.Namespace) -> int:
    """Rebuild a copy's viewer index and render missing thumbnails (`cache refresh`)."""
    try:
        counts = Cache(open_library(args.copy)).refresh(render=not args.no_render)
    except (LibraryError, LogCorrupt, OSError) as e:
        print(f"photokeep: {e}", file=sys.stderr)
        return 1
    except sqlite3.Error as e:
        return _cache_db_error(e)
    if args.json:
        print(json.dumps(counts))
        return 0
    print("\n".join(f"{what.replace('_', ' ')}: {n}" for what, n in counts.items()))
    missing = media.available()[1]
    if counts["skipped_render"] and not args.no_render and missing:
        print(f"to render thumbnails, install: {', '.join(missing)}")
    return 0


def _port(text: str) -> int:
    if not text.isdigit() or not 1 <= int(text) <= 65535:
        raise argparse.ArgumentTypeError(f"{text!r} is not a port number (1-65535)")
    return int(text)


def _serve_args(p: argparse.ArgumentParser) -> None:
    _copy_arg(p)
    p.add_argument("--port", type=_port, default=8765,
                   help=f"first port to try (default 8765; up to {server.PORTS} are tried)")
    p.add_argument("--no-browser", action="store_true", help="only print the address; open no browser")


def cmd_serve(args: argparse.Namespace) -> int:
    """Open the viewer for a copy (runs until Ctrl+C)."""
    try:
        lib = open_library(args.copy)
        srv = server.make_server(lib, args.port)
    except (LibraryError, LogCorrupt, OSError) as e:
        print(f"photokeep: {e}", file=sys.stderr)
        return 1
    except sqlite3.Error as e:
        return _cache_db_error(e)
    url = f"http://127.0.0.1:{srv.server_port}/"
    text = f"Photos: {lib.root}\nOpen {url}  (Ctrl+C to stop)"
    print(json.dumps({"root": str(lib.root), "url": url}) if args.json else text, flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


def _app_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("action", choices=["install"])
    _copy_arg(p)


def cmd_app(args: argparse.Namespace) -> int:
    """Put this Photokeep in a copy's app/ and refresh its launchers (`app install`)."""
    try:
        lib = open_library(args.copy)
        with locked(lib):
            appcopy.restore(lib)  # finish an app swap that was cut off first
            appcopy.install(lib)
    except (LibraryError, OSError) as e:
        print(f"photokeep: {e}", file=sys.stderr)
        return 1
    print(json.dumps({"root": str(lib.root), "version": __version__}) if args.json
          else f"app {__version__} installed in {lib.app}")
    return 0


def _date_args(p: argparse.ArgumentParser) -> None:
    _copy_arg(p)
    p.add_argument("taken", help="local wall clock, YYYY-MM-DDTHH:MM:SS")
    p.add_argument("items", nargs="+", help="item ids")
    p.add_argument("--estimated", action="store_true", help="mark the date as an estimate")


def cmd_date(args: argparse.Namespace) -> int:
    """Set the date of items whose files carry none or a wrong one; files move to that month's folder."""
    try:
        lib = open_library(args.copy)
        with locked(lib):
            known = fold(read_all(lib)).items
            unknown = [i for i in args.items if i not in known]
            if unknown:
                print(f"photokeep: not an item of this copy: {unknown[0]}", file=sys.stderr)
                return 1
            changes = [events.new_event(lib, "date", item=i, taken=args.taken, estimated=args.estimated)
                       for i in dict.fromkeys(args.items)]
            if not all(events.valid(e) for e in changes):
                print(f"photokeep: not a date: {args.taken} (use YYYY-MM-DDTHH:MM:SS)", file=sys.stderr)
                return 1
            events.append(lib, changes)
            state = fold(read_all(lib))
            failed = apply_layout(lib, plan_layout(lib, state, scan(lib)))
        Cache(lib).refresh_items(set(args.items))
    except (LibraryError, OSError, sqlite3.Error) as e:
        print(f"photokeep: {e}", file=sys.stderr)
        return 1
    print(json.dumps({"dated": len(changes), "failed": failed}) if args.json
          else f"{len(changes)} items dated {args.taken}" + (f"; {len(failed)} files could not move" if failed else ""))
    return 2 if failed else 0


def cmd_pin(args: argparse.Namespace) -> int:
    """Set the PIN that unlocks the viewer's Hidden album; also the way back from a forgotten one."""
    try:
        lib = open_library(args.copy)
        pin = getpass.getpass("New PIN for Hidden: ")
        if getpass.getpass("Again: ") != pin:
            print("photokeep: the PINs differ; nothing changed", file=sys.stderr)
            return 1
        record = pinlock.new_pin(pin)
        with locked(lib):
            events.append(lib, [events.new_event(lib, "pin", **record)])
    except (ValueError, LibraryError, OSError) as e:
        print(f"photokeep: {e}", file=sys.stderr)
        return 1
    print(json.dumps({"root": str(lib.root), "pin": True}) if args.json else "PIN set; sync carries it to the other copies")
    return 0


def _migrate_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("old", type=Path, help="the prototype library (the folder holding .library/)")
    _copy_arg(p)
    p.add_argument("--raw", type=Path, required=True, metavar="DIR",
                   help="the export's extracted raw/ folder (partN/...), with exif.json beside it")
    p.add_argument("--zip", dest="zips", type=Path, nargs="+", required=True, metavar="FILE",
                   help="the export's zips: media in them that the library no longer has is blocked")
    p.add_argument("--dry-run", action="store_true", help="check and count only; change nothing")


def _migrate_text(s: dict, dry_run: bool) -> str:
    lines = [f"{what.replace('_', ' ')}: {n}" for what, n in s.items() if what not in ("merged", "problems")]
    merged = [f"{m['source']} into row {m['into']}" for m in s["merged"]]
    problems = [f"{p['source']}: {p['problem']}" for p in s["problems"]]
    lines += [f"merged: {_some(merged)}", f"problems: {_some(problems)}"]
    if dry_run:
        lines.append("dry run: nothing changed; run again without --dry-run to migrate")
    return "\n".join(lines)


def cmd_migrate_v0(args: argparse.Namespace) -> int:
    """Fill a new copy from the prototype library, once (copies; the prototype is never changed)."""
    try:
        s = migrate_v0.migrate(args.old, args.raw, args.zips, open_library(args.copy), args.dry_run,
                               progress=lambda line: print(line, file=sys.stderr, flush=True))
    except (LibraryError, LogCorrupt, CopyError, OSError, migrate_v0.MigrationError, zipscan.ZipScanError) as e:
        print(f"photokeep: {e}", file=sys.stderr)
        return 1
    except sqlite3.Error as e:
        print(f"photokeep: database error ({e})", file=sys.stderr)
        return 1
    print(json.dumps(s) if args.json else _migrate_text(s, args.dry_run))
    return 2 if s["problems"] else 0  # done, but some rows or zip members need the owner's look


def _import_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("adapter", choices=sorted(ADAPTERS), help="what the sources are")
    p.add_argument("sources", type=Path, nargs="+", metavar="source",
                   help="takeout: every part (a .zip, or a folder holding Takeout/Google Photos); folder: folders")
    p.add_argument("--into", type=Path, required=True, metavar="COPY", help="the copy to import into")
    p.add_argument("--dry-run", action="store_true", help="count what would be imported; change nothing")


def _import_text(s: dict, dry_run: bool) -> str:
    lines = [f"{what.replace('_', ' ')}: {n}" for what, n in s.items() if what != "problems"]
    lines += [f"problems: {len(s['problems'])}", *(f"{p['source_path']}: {p['reason']}" for p in s["problems"])]
    if dry_run:
        lines.append("dry run: nothing changed; run again without --dry-run to import")
    return "\n".join(lines)


def cmd_import(args: argparse.Namespace) -> int:
    """Import a Google Takeout or folders of photos into a copy (shows the counts only, with --dry-run)."""
    try:
        lib = open_library(args.into)
        candidates, kept = ADAPTERS[args.adapter](args.sources)
        s = importer.run(lib, args.adapter, candidates, kept, args.dry_run, datetime.now(UTC),
                         lambda line: print(line, file=sys.stderr, flush=True), roots=args.sources)
    except (importer.ImportFailed, LibraryError, LogCorrupt, CopyError, OSError) as e:
        print(f"photokeep: {e}", file=sys.stderr)
        return 1
    except sqlite3.Error as e:
        return _cache_db_error(e)
    print(json.dumps(s) if args.json else _import_text(s, args.dry_run))
    return 2 if s["problems"] else 0  # done, but some files need the owner's look


COMMANDS["import"], ARGUMENTS["import"] = cmd_import, _import_args
COMMANDS["verify"], ARGUMENTS["verify"] = cmd_verify, _verify_args
COMMANDS["repair"], ARGUMENTS["repair"] = cmd_repair, _repair_args
COMMANDS["status"], ARGUMENTS["status"] = cmd_status, _copy_arg
COMMANDS["cache"], ARGUMENTS["cache"] = cmd_cache, _cache_args
COMMANDS["serve"], ARGUMENTS["serve"] = cmd_serve, _serve_args
COMMANDS["app"], ARGUMENTS["app"] = cmd_app, _app_args
COMMANDS["pin"], ARGUMENTS["pin"] = cmd_pin, _copy_arg
COMMANDS["date"], ARGUMENTS["date"] = cmd_date, _date_args
COMMANDS["migrate-v0"], ARGUMENTS["migrate-v0"] = cmd_migrate_v0, _migrate_args


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="photokeep")
    parser.add_argument("--version", action="store_true", help="print the version and exit")
    sub = parser.add_subparsers(dest="command", metavar="command")
    for name, handler in COMMANDS.items():
        doc = (handler.__doc__ or "").strip()
        p = sub.add_parser(name, help=doc.splitlines()[0] if doc else None)
        p.add_argument("--json", action="store_true", help="machine-readable output")
        if name in ARGUMENTS:
            ARGUMENTS[name](p)
        p.set_defaults(handler=handler)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        print(f"photokeep {__version__}")
        return 0
    if args.command is None:
        parser.print_help()
        return 2
    return args.handler(args)
