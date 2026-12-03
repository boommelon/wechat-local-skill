from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime

from . import __version__
from . import review
from .core import (AccessError, account_list, contacts, database_for, freshness,
                   moments, open_db, public_message, resolve_chat, running_clients, state_lock)


def capabilities():
    return {"version": __version__, "backend": "readonly_process_memory_plus_local_wcdb",
            "gui_automation": False, "process_memory_writes": False,
            "interfaces": {"status": "implemented", "accounts": "implemented",
                           "contacts": "implemented", "sessions": "implemented",
                           "history": "implemented", "moments": "implemented",
                           "search": "implemented", "changes": "implemented", "members": "implemented",
                           "export": "implemented",
                           "send_text": "native_profile_unresolved",
                           "send_text_uia_script": "verified_opt_in_profile_or_code_signature",
                           "send_image_uia_script": "verified_opt_in_file_dialog_profile",
                           "moment_publish": "native_profile_unresolved",
                           "moment_like": "native_profile_unresolved",
                           "moment_comment": "native_profile_unresolved"},
            "data_scope": "locally_cached_data_only; not all server-side history",
            "experimental_control_send": {
                "script": "scripts/try_control_send.py", "default_enabled": False,
                "verified_client_version": "4.1.15.13", "native_interface": False,
                "verified_client_versions": ["4.1.15.13", "4.2.1.8"],
                "profile_sha256": "10f8e995453e2da46d4f2b5080cd6da1f13cc5147746adc119ceae38cb039de5",
                "accessibility_flag": "pinned_profile_hash_or_unique_code_signature",
                "requires_explicit_authorization": ["recipient_and_text", "temporary_accessibility", "control_input"],
                "verified_route": "uia_located_mouse_click_and_value_pattern",
                "verified_route_without_control_input": "uia_value_pattern_and_posted_click_4.2.1.8",
                "keyboard_fallback": "unit_tested_not_live_verified",
                "confirmation": "unique_new_outgoing_record_via_message_shard_Name2Id"},
            "experimental_image_send": {
                "script": "scripts/try_control_send_media.py", "default_enabled": False,
                "verified_route": "uia_file_dialog_and_control_click",
                "verified_client_version": "4.1.15.13", "formats": ["png", "jpeg"],
                "verified_client_versions": ["4.1.15.13", "4.2.1.8"],
                "verified_route_without_control_input": "posted_click_and_dialog_command_4.2.1.8",
                "live_verified_formats": ["png"],
                "native_interface": False, "screenshots": False,
                "clipboard_route": "unverified; unsupported handle formats refused_without_mutation",
                "confirmation": "exact_selected_file_path_and_unique_new_outgoing_image_record"}}


def bounded(value):
    n = int(value)
    if not 1 <= n <= 200:
        raise argparse.ArgumentTypeError("limit must be between 1 and 200")
    return n


def nonnegative(value):
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError("offset cannot be negative")
    return n


def local_time(value):
    try:
        return datetime.fromtimestamp(value).isoformat(timespec="seconds") if value else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def readable(row, redact=False):
    if redact:
        row = review.redact_message(row)
    if "create_time" in row:
        row = dict(row, create_time_text=local_time(row["create_time"]))
    return row


def timestamp(value):
    try:
        return int(datetime.fromisoformat(value).timestamp())
    except (ValueError, OverflowError, OSError) as exc:
        raise argparse.ArgumentTypeError("Expected ISO date or datetime") from exc


def parser():
    p = argparse.ArgumentParser(description="微信本地数据接口：默认只读，不使用 Computer Use")
    p.add_argument("--db-dir")
    p.add_argument("--account")
    subs = p.add_subparsers(dest="command", required=True)
    for name in ("capabilities", "status", "accounts", "doctor"):
        subs.add_parser(name)
    s = subs.add_parser("sessions")
    s.add_argument("--limit", type=bounded, default=20)
    c = subs.add_parser("contacts")
    c.add_argument("--query", default="")
    c.add_argument("--limit", type=bounded, default=50)
    h = subs.add_parser("history")
    h.add_argument("--chat", required=True)
    h.add_argument("--limit", type=bounded, default=20)
    h.add_argument("--offset", type=nonnegative, default=0)
    h.add_argument("--redact", action="store_true", help="mask common numbers and email like export")
    for name in ("search", "export", "changes", "members"):
        cmd = subs.add_parser(name)
        cmd.add_argument("--chat", required=True)
        if name in ("search", "export"):
            for flag in ("--since", "--until"):
                cmd.add_argument(flag, type=timestamp, required=(name == "export"))
        if name != "export":
            cmd.add_argument("--limit", type=bounded, default=50)
        if name == "search":
            cmd.add_argument("--query", required=True)
            cmd.add_argument("--sender", help="me, incoming or exact sender username")
            cmd.add_argument("--context", type=int, choices=range(6), default=1)
            cmd.add_argument("--redact", action="store_true", help="mask common numbers and email like export")
        if name == "changes":
            cmd.add_argument("--cursor")
            cmd.add_argument("--checkpoint")
            cmd.add_argument("--ack")
            cmd.add_argument("--start-now", action="store_true")
        if name == "members":
            cmd.add_argument("--query", default="")
            cmd.add_argument("--offset", type=nonnegative, default=0)
        if name == "export":
            cmd.add_argument("--format", choices=("jsonl", "markdown"), default="jsonl")
            cmd.add_argument("--out", required=True)
    m = subs.add_parser("moments")
    m.add_argument("--author", help="精确的内部用户名、微信号、昵称或备注")
    m.add_argument("--limit", type=bounded, default=20)
    m.add_argument("--offset", type=nonnegative, default=0)
    s = subs.add_parser("send")
    s.add_argument("--chat", required=True)
    s.add_argument("--text", required=True)
    s.add_argument("--commit", action="store_true")
    return p


def execute(args):
    if args.command == "capabilities":
        return capabilities()
    if os.name != "nt":
        raise AccessError("This runtime requires Windows x64")
    if args.command == "status":
        clients = running_clients()
        versions = sorted({p.get("version") for p in clients if p.get("version")})
        verified = capabilities()["experimental_control_send"]["verified_client_versions"]
        return {"processes": clients, "capabilities": capabilities(),
                "current_profile": {"client_versions": versions, "read_health": "run_doctor",
                                    "main_pids": [p["pid"] for p in clients if p.get("main")],
                                    "uia_send": "needs_hash_preflight" if versions == ["4.1.15.13"]
                                    else "needs_signature_preflight" if versions and set(versions) <= set(verified)
                                    else "not_verified_for_running_client"}}
    if args.command == "accounts":
        root, accounts = account_list(args.db_dir)
        return {"db_dir": root, "accounts": accounts}
    if args.command == "send" and args.commit:
        raise AccessError("Native write ABI not validated for this client; no message was sent. No GUI fallback.")
    with state_lock():
        db = open_db(args.db_dir, args.account)
        if args.command == "doctor":
            checks = {}
            for basename, sql in (
                ("contact.db", "SELECT count(*) FROM contact"),
                ("session.db", "SELECT count(*) FROM SessionTable"),
                ("sns.db", "SELECT count(*) FROM SnsTimeLine"),
            ):
                try:
                    with contextlib.closing(database_for(db, basename)) as conn:
                        count = conn.execute(sql).fetchone()[0]
                        integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
                    checks[basename] = {"rows": count, "quick_check": integrity}
                except Exception as exc:
                    checks[basename] = {"error": str(exc)}
            try:
                sample = db.get_messages("filehelper", limit=3)
                checks["history"] = {"chat": "filehelper", "sample_count": len(sample),
                                     "text_count": sum(row["type"] == "文本" for row in sample)}
            except Exception as exc:
                checks["history"] = {"error": str(exc)}
            result = {"checks": checks, "selected_databases": len(db._db_files),
                      "validated_keys": len(db._keys), "unkeyed": db.unkeyed,
                      "key_cache": "DPAPI; plaintext databases protected by per-user DACL",
                      "read_checks_passed": all("error" not in check and check.get("quick_check", "ok") == "ok"
                                                for check in checks.values())}
        elif args.command == "contacts":
            result = {"contacts": contacts(db, args.query, args.limit)}
        elif args.command == "sessions":
            rows = db.get_sessions(args.limit)
            for row in rows:
                row["display_name"] = db.get_nickname(row["username"])
                row["last_time_text"] = local_time(row.get("last_time"))
            result = {"sessions": rows}
        elif args.command == "history":
            target = resolve_chat(db, args.chat)
            result = {"chat": target, "messages": [readable(public_message(row), args.redact) for row in
                       db.get_messages(target["username"], args.limit, args.offset)]}
            if args.redact:
                result["redaction"] = review.REDACTION
        elif args.command in ("search", "changes", "members", "export"):
            target = resolve_chat(db, args.chat)
            user = target["username"]
            if args.command == "changes":
                health = freshness(db)
                if health["wal_merge_failed"] or db.unkeyed:
                    raise AccessError("Incomplete snapshot; checkpoint not advanced")
                result = review.changes(db, user, args)
                if freshness(db)["wal_merge_failed"]:
                    raise AccessError("Snapshot refresh incomplete; do not acknowledge this page")
            elif args.command == "members":
                if not user.endswith("@chatroom"):
                    raise AccessError("Expected a group chat")
                term = args.query.casefold()
                matched = [m for m in db.get_group_members(user)
                           if any(term in (m.get(k) or "").casefold() for k in ("username", "nick_name", "remark"))]
                result = {"members": matched[args.offset:args.offset + args.limit], "total": len(matched)}
            else:
                with review.window(db, user, args.since, args.until) as rows:
                    if args.command == "search":
                        if not args.query.strip():
                            raise AccessError("--query must not be blank")
                        result = review.search(rows, args)
                        for hit in result["hits"]:
                            hit["match"] = readable(hit["match"], args.redact)
                            hit["before"] = [readable(row, args.redact) for row in hit["before"]]
                            hit["after"] = [readable(row, args.redact) for row in hit["after"]]
                        if args.redact:
                            result["redaction"] = review.REDACTION
                    else:
                        result = review.export(rows, args.out, args.format)
            result["chat"] = target
        elif args.command == "moments":
            author = resolve_chat(db, args.author)["username"] if args.author else None
            result = {"moments": moments(db, args.limit, args.offset, author)}
        elif args.command == "send":
            target = resolve_chat(db, args.chat)
            result = {"dry_run": True, "sent": False, "chat": target,
                      "text": args.text, "text_sha256": hashlib.sha256(args.text.encode()).hexdigest(),
                      "blocked_by": "native_write_profile_unresolved"}
        else:
            raise AccessError("Unsupported command")
        result["freshness"] = freshness(db)
        return result


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        result = execute(parser().parse_args(argv))
        output = {"ok": True, "result": result}
        status = 0
        if isinstance(result.get("read_checks_passed"), bool) and not result["read_checks_passed"]:
            output["ok"], status = False, 2
    except (AccessError, RuntimeError, OSError, sqlite3.Error) as exc:
        output = {"ok": False, "error": str(exc)}
        status = 2
    print(json.dumps(output, ensure_ascii=False, default=str))
    return status


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
