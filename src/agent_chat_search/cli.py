"""Search local Codex, Claude Code, and Antigravity conversations."""

import argparse
import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlparse

_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.IGNORECASE)
_UNITS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}
_ALL_ROLES = ("user", "assistant", "context", "developer")
_DEFAULT_ROLES = ("user", "assistant")
_TEXT_TYPES = ("text", "input_text", "output_text")


def _text(content):
    """Extract visible text from a string or message content blocks."""
    if isinstance(content, str):
        return content
    return "\n".join(
        part["text"] for part in content if part.get("type") in _TEXT_TYPES
    )


def _codex_items(message):
    """Yield (role, kind, text) items from a Codex message payload."""
    role = message.get("role")
    if role not in ("user", "assistant", "developer"):
        return
    content = message.get("content") or []
    if role == "assistant":
        text = _text(content)
        if text:
            yield "assistant", "assistant.text", text
        return
    meta = message.get("internal_chat_message_metadata_passthrough") or {}
    kinds = meta.get("content_item_kinds") or []
    item_meta = meta.get("content_item_metadata") or []
    if content and len(kinds) == len(content) and len(item_meta) == len(content):
        for part, kind, entry in zip(content, kinds, item_meta):
            if part.get("type") not in _TEXT_TYPES:
                continue
            provenance = (entry.get("provenance") or {}).get("type")
            item_role = (
                "developer"
                if role == "developer"
                else ("user" if provenance == "user" else "context")
            )
            text = part["text"]
            if text:
                yield item_role, kind, text
        return
    # Fall back for legacy Codex messages without item-level metadata.
    text = _text(content)
    if text:
        yield role, f"{role}.text", text


def _json_messages(path, source):
    """Yield (role, kind, line_number, text) messages from a JSONL transcript."""
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if source == "codex":
                if record.get("type") != "response_item":
                    continue
                message = record["payload"]
                if message.get("type") != "message":
                    continue
                for role, kind, text in _codex_items(message):
                    yield role, kind, line_number, text
                continue
            if record.get("type") not in _DEFAULT_ROLES:
                continue
            message = record["message"]
            role = message.get("role")
            if role not in _DEFAULT_ROLES:
                continue
            is_meta = bool(record.get("isMeta"))
            item_role = "context" if is_meta else role
            kind = "meta" if is_meta else f"{role}.text"
            yield item_role, kind, line_number, _text(message.get("content") or [])


def _varint(data, offset):
    """Read an unsigned Protobuf varint and return the next offset."""
    value = 0
    for shift in range(0, 70, 7):
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError("Invalid Protobuf varint")


def _protobuf_bytes(data, field):
    """Yield length-delimited values for a Protobuf field number."""
    offset = 0
    while offset < len(data):
        tag, offset = _varint(data, offset)
        wire = tag & 7
        if wire == 2:
            size, offset = _varint(data, offset)
            end = offset + size
            if end > len(data):
                raise ValueError("Truncated Protobuf field")
            if tag >> 3 == field:
                yield data[offset:end]
            offset = end
        elif wire == 0:
            _, offset = _varint(data, offset)
        elif wire in (1, 5):
            offset += 8 if wire == 1 else 4
        else:
            raise ValueError(f"Unsupported Protobuf wire type {wire}")


def _agy_messages(path):
    """Yield user inputs and assistant replies from known Antigravity steps."""
    query = """
        SELECT idx, step_type, step_payload
        FROM steps
        WHERE step_type IN (14, 15) AND step_format = 0
        ORDER BY idx
    """
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        for index, step_type, payload in db.execute(query):
            role, kind, outer, inner = (
                ("user", "user.text", 19, 2)
                if step_type == 14
                else ("assistant", "assistant.text", 20, 1)
            )
            for message in _protobuf_bytes(payload or b"", outer):
                for content in _protobuf_bytes(message, inner):
                    yield role, kind, index, content.decode("utf-8")
        # Report messages hidden behind a step format this parser does not know.
        (unsupported,) = db.execute(
            "SELECT COUNT(*) FROM steps WHERE step_type IN (14, 15) AND step_format != 0"
        ).fetchone()
        if unsupported:
            raise ValueError(
                f"{unsupported} message steps use an unsupported step_format"
            )


def _sessions(source):
    """Discover local transcript files and extract their IDs from filenames."""
    home = Path.home()
    codex = home / ".codex"
    roots = {
        "codex": (codex / "sessions", codex / "archived_sessions"),
        "claude": (home / ".claude" / "projects",),
        "agy": tuple(
            home / ".gemini" / app / "conversations"
            for app in ("antigravity-cli", "antigravity")
        ),
    }
    pattern = "*.db" if source == "agy" else "*.jsonl"
    for root in roots[source]:
        for path in root.rglob(pattern):
            match = _ID.search(path.stem)
            if match:
                yield source, match[0], path


def _cwd(path, source):
    """Read the session working directory from transcript metadata."""
    if source == "agy":
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            row = db.execute(
                "SELECT data FROM trajectory_metadata_blob WHERE id = 'main'"
            ).fetchone()
        data = row[0] if row and row[0] else b""
        uris = [
            value.decode("utf-8")
            for outer in _protobuf_bytes(data, 1)
            for value in _protobuf_bytes(outer, 1)
        ] or [value.decode("utf-8") for value in _protobuf_bytes(data, 7)]
        return unquote(urlparse(uris[0]).path) if uris else None
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if source == "codex":
                if record.get("type") == "session_meta":
                    return record["payload"].get("cwd")
                return None
            if "cwd" in record:
                return record["cwd"]
    return None


def _roles(value):
    """Parse a comma-separated list of message roles."""
    roles = tuple(
        dict.fromkeys(item.strip() for item in value.split(",") if item.strip())
    )
    invalid = [role for role in roles if role not in _ALL_ROLES]
    if not roles or invalid:
        raise argparse.ArgumentTypeError(
            f"use comma-separated roles from: {', '.join(_ALL_ROLES)}"
        )
    return frozenset(roles)


def _duration(value):
    """Parse a duration such as 30m, 12h, 7d, or 2w into seconds."""
    match = re.fullmatch(r"(\d+)([mhdw])", value)
    if not match:
        raise argparse.ArgumentTypeError("use a number and unit m, h, d, or w")
    return int(match[1]) * _UNITS[match[2]]


def _snippet(message, match):
    """Return a bounded fragment around the first match."""
    start, end = match.span()
    left = max(0, start - 70)
    right = min(len(message), max(end + 100, left + 180))
    prefix = "…" if left else ""
    suffix = "…" if right < len(message) else ""
    return prefix + message[left:right] + suffix


def main():
    """Parse the query and search newest local transcript files first."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("keyword", nargs="?", help="Case-insensitive literal text")
    parser.add_argument("--id", help="Full or leading session ID")
    parser.add_argument(
        "--source", choices=("all", "codex", "claude", "agy"), default="all"
    )
    parser.add_argument(
        "--role",
        type=_roles,
        default=frozenset(_DEFAULT_ROLES),
        help="Comma-separated roles: user, assistant, context, developer",
    )
    parser.add_argument("--cwd", help="Only sessions under this working directory")
    parser.add_argument(
        "--since", type=_duration, help="Only files modified within e.g. 7d, 12h"
    )
    parser.add_argument("--limit", type=int, default=20, help="0 means unlimited")
    parser.add_argument("--full", action="store_true", help="Show full messages")
    args = parser.parse_args()
    if not args.keyword and not args.id and not args.cwd:
        parser.error("provide a keyword, --id, or --cwd")
    if args.limit < 0:
        parser.error("--limit must be nonnegative")

    target_cwd = Path(args.cwd).expanduser().resolve() if args.cwd else None

    pattern = (
        re.compile(re.escape(args.keyword), re.IGNORECASE) if args.keyword else None
    )
    sources = ("codex", "claude", "agy") if args.source == "all" else (args.source,)
    cutoff = time.time() - args.since if args.since else 0
    id_prefix = args.id.lower() if args.id else None
    sessions = sorted(
        (
            (mtime, source, session_id, path)
            for source in sources
            for _, session_id, path in _sessions(source)
            if not id_prefix or session_id.lower().startswith(id_prefix)
            if (mtime := path.stat().st_mtime) >= cutoff
        ),
        key=lambda item: item[0],
        reverse=True,
    )
    count = 0
    incomplete = False
    for _, source, session_id, path in sessions:
        try:
            if target_cwd:
                session_cwd = _cwd(path, source)
                if not session_cwd or not Path(session_cwd).resolve().is_relative_to(
                    target_cwd
                ):
                    continue
            messages = (
                _agy_messages(path) if source == "agy" else _json_messages(path, source)
            )
            with closing(messages):
                for role, kind, location, message in messages:
                    if not message or role not in args.role:
                        continue
                    match = pattern.search(message) if pattern else None
                    if pattern and not match:
                        continue
                    print(
                        json.dumps(
                            {
                                "source": source,
                                "session_id": session_id,
                                "path": str(path),
                                "location_kind": "step" if source == "agy" else "line",
                                "location": location,
                                "role": role,
                                "kind": kind,
                                "text": (
                                    message
                                    if args.full or not pattern
                                    else _snippet(message, match)
                                ),
                            },
                            ensure_ascii=False,
                        )
                    )
                    count += 1
                    if args.limit and count >= args.limit:
                        return 2 if incomplete else 0
        except (OSError, sqlite3.Error, ValueError, IndexError) as error:
            print(f"Skipped unreadable transcript {path}: {error}", file=sys.stderr)
            incomplete = True
    if not count:
        print("No matching messages.", file=sys.stderr)
    return 2 if incomplete else int(not count)


if __name__ == "__main__":
    raise SystemExit(main())
