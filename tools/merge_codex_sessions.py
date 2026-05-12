#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


DEFAULT_SANDBOX_POLICY = '{"type":"danger-full-access"}'
DEFAULT_APPROVAL_MODE = "never"
DEFAULT_MEMORY_MODE = "enabled"
DEFAULT_SOURCE = "vscode"
DEFAULT_PROVIDER = "openai"
REQUIRED_THREAD_COLUMNS = {
    "id",
    "rollout_path",
    "created_at",
    "updated_at",
    "source",
    "model_provider",
    "cwd",
    "title",
    "sandbox_policy",
    "approval_mode",
    "tokens_used",
    "has_user_event",
    "archived",
    "cli_version",
    "first_user_message",
    "memory_mode",
    "created_at_ms",
    "updated_at_ms",
}


@dataclass
class Rollout:
    id: str
    path: Path
    archived: int
    created_at: int
    updated_at: int
    created_at_ms: int
    updated_at_ms: int
    source: str
    model_provider: str
    cwd: str
    title: str
    first_user_message: str
    cli_version: str
    model: str | None
    reasoning_effort: str | None
    has_user_event: int


def main() -> int:
    args = parse_args()
    codex_home = args.codex_home.expanduser().resolve()
    state_db = codex_home / "state_5.sqlite"

    if not state_db.exists():
        print(f"ERROR: state database not found: {state_db}", file=sys.stderr)
        return 2

    provider = args.provider or current_provider(codex_home)
    if not provider.strip():
        print("ERROR: target provider cannot be empty", file=sys.stderr)
        return 2
    provider = provider.strip()

    rollouts = scan_rollouts(codex_home)

    if not rollouts:
        print(f"No rollout jsonl files found under {codex_home}")
        return 0

    conn = sqlite3.connect(state_db, timeout=30)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        validate_database(conn)
        existing = {
            row["id"]: row
            for row in conn.execute(
                "SELECT id, model_provider, rollout_path, archived FROM threads"
            )
        }
        missing = [rollout for rollout in rollouts if rollout.id not in existing]
        relinked = [
            rollout
            for rollout in rollouts
            if rollout.id in existing
            and (
                str(rollout.path) != existing[rollout.id]["rollout_path"]
                or rollout.archived != existing[rollout.id]["archived"]
            )
        ]
        provider_counts = {
            key: value
            for key, value in conn.execute(
                "SELECT model_provider, COUNT(*) FROM threads GROUP BY model_provider"
            )
        }
        to_normalize = conn.execute(
            "SELECT COUNT(*) FROM threads WHERE model_provider != ?",
            (provider,),
        ).fetchone()[0]

        print(f"Codex home: {codex_home}")
        print(f"Target provider: {provider}")
        print(f"Rollout files found: {len(rollouts)}")
        print(f"Threads already indexed: {len(existing)}")
        print(f"Missing index rows to add: {len(missing)}")
        print(f"Moved/archive rows to relink: {len(relinked)}")
        print(f"Provider rows to normalize: {to_normalize}")
        print("Current provider split:")
        for name, count in sorted(provider_counts.items()):
            print(f"  - {name}: {count}")

        if not args.apply:
            print()
            print("Dry run only. Re-run with --apply to write changes.")
            return 0

        if not args.force and codex_is_running():
            raise RuntimeError(
                "Codex appears to be running. Close Codex completely, then run "
                "again. Use --force only if you are sure no Codex process is "
                "using the database."
            )

        backup_path = backup_database(conn, codex_home, state_db)
        conn.execute("BEGIN IMMEDIATE")

        for rollout in missing:
            insert_thread(conn, rollout, provider if args.normalize_provider else None)

        for rollout in relinked:
            conn.execute(
                """
                UPDATE threads
                SET rollout_path = ?, archived = ?, updated_at = MAX(updated_at, ?),
                    updated_at_ms = MAX(COALESCE(updated_at_ms, 0), ?)
                WHERE id = ?
                """,
                (
                    str(rollout.path),
                    rollout.archived,
                    rollout.updated_at,
                    rollout.updated_at_ms,
                    rollout.id,
                ),
            )

        if args.normalize_provider:
            conn.execute("UPDATE threads SET model_provider = ?", (provider,))

        post_write_checks(
            conn=conn,
            provider=provider,
            normalize_provider=args.normalize_provider,
            rollout_ids={rollout.id for rollout in rollouts},
            before_thread_count=len(existing),
        )
        validate_database(conn)
        conn.commit()
        validate_database(conn)
    finally:
        conn.close()

    print()
    print(f"Backup: {backup_path}")
    print("Applied. Restart Codex to refresh the session list.")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Merge Codex local session indexes across account login and custom API "
            "providers. Defaults to a dry run."
        )
    )
    parser.add_argument(
        "--codex-home",
        type=Path,
        default=Path.home() / ".codex",
        help="Codex home directory. Default: ~/.codex",
    )
    parser.add_argument(
        "--provider",
        help=(
            "Provider name to make visible. If omitted, read model_provider from "
            "config.toml; when config.toml is absent, use openai."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write changes. Without this flag the script only prints a preview.",
    )
    parser.add_argument(
        "--no-normalize-provider",
        dest="normalize_provider",
        action="store_false",
        help="Only rebuild/relink missing index rows; do not rewrite model_provider.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Apply even if a Codex process appears to be running.",
    )
    parser.set_defaults(normalize_provider=True)
    return parser.parse_args()


def current_provider(codex_home: Path) -> str:
    config = codex_home / "config.toml"
    if not config.exists():
        return DEFAULT_PROVIDER

    text = config.read_text(encoding="utf-8", errors="replace")
    match = re.search(r'(?m)^\s*model_provider\s*=\s*["\']([^"\']+)["\']', text)
    if match:
        return match.group(1)
    return DEFAULT_PROVIDER


def validate_database(conn: sqlite3.Connection) -> None:
    result = conn.execute("PRAGMA quick_check").fetchone()[0]
    if result != "ok":
        raise RuntimeError(f"sqlite quick_check failed: {result}")

    columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(threads)")
    }
    missing = sorted(REQUIRED_THREAD_COLUMNS - columns)
    if missing:
        raise RuntimeError(
            "unsupported Codex state schema; missing threads columns: "
            + ", ".join(missing)
        )


def codex_is_running() -> bool:
    current_pid = os.getpid()
    if os.name == "nt":
        return windows_codex_is_running(current_pid)
    return posix_codex_is_running(current_pid)


def windows_codex_is_running(current_pid: int) -> bool:
    try:
        result = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    if result.returncode != 0:
        return False

    for line in result.stdout.splitlines():
        parts = [part.strip('"') for part in line.split('","')]
        if len(parts) < 2:
            continue
        name = parts[0].lower()
        try:
            pid = int(parts[1])
        except ValueError:
            pid = -1
        if pid == current_pid:
            continue
        if name in {"codex.exe", "codex"}:
            return True
    return False


def posix_codex_is_running(current_pid: int) -> bool:
    try:
        result = subprocess.run(
            ["ps", "-eo", "pid=,comm="],
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    if result.returncode != 0:
        return False

    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        pid_text, _, command = stripped.partition(" ")
        try:
            pid = int(pid_text)
        except ValueError:
            continue
        if pid == current_pid:
            continue
        if Path(command).name.lower() == "codex":
            return True
    return False


def scan_rollouts(codex_home: Path) -> list[Rollout]:
    roots = [
        (codex_home / "sessions", 0),
        (codex_home / "archived_sessions", 1),
    ]
    rollouts: list[Rollout] = []
    seen: set[str] = set()

    for root, archived in roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*.jsonl")):
            rollout = parse_rollout(path, archived)
            if rollout is None:
                continue
            if rollout.id in seen:
                continue
            seen.add(rollout.id)
            rollouts.append(rollout)

    return rollouts


def parse_rollout(path: Path, archived: int) -> Rollout | None:
    meta: dict | None = None
    first_user_message = ""
    has_user_event = 0
    first_ts_ms: int | None = None
    last_ts_ms: int | None = None
    model: str | None = None
    reasoning_effort: str | None = None

    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue

                ts_ms = parse_timestamp_ms(record.get("timestamp"))
                if ts_ms is not None:
                    first_ts_ms = ts_ms if first_ts_ms is None else min(first_ts_ms, ts_ms)
                    last_ts_ms = ts_ms if last_ts_ms is None else max(last_ts_ms, ts_ms)

                if record.get("type") == "session_meta":
                    meta = record.get("payload") or meta
                    meta_ts_ms = parse_timestamp_ms((meta or {}).get("timestamp"))
                    if meta_ts_ms is not None:
                        first_ts_ms = (
                            meta_ts_ms
                            if first_ts_ms is None
                            else min(first_ts_ms, meta_ts_ms)
                        )

                payload = record.get("payload") or {}
                if record.get("type") == "turn_context":
                    model = payload.get("model") or model
                    reasoning_effort = payload.get("effort") or reasoning_effort

                if payload.get("type") == "message" and payload.get("role") == "user":
                    text = message_text(payload)
                    if meaningful_user_message(text):
                        has_user_event = 1
                        if not first_user_message:
                            first_user_message = text
    except OSError:
        return None

    if not meta:
        return None

    thread_id = str(meta.get("id") or "").strip()
    if not thread_id:
        return None

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    created_at_ms = first_ts_ms or parse_timestamp_ms(meta.get("timestamp")) or now_ms
    updated_at_ms = last_ts_ms or created_at_ms
    title = make_title(first_user_message) or thread_id

    return Rollout(
        id=thread_id,
        path=path.resolve(),
        archived=archived,
        created_at=created_at_ms // 1000,
        updated_at=updated_at_ms // 1000,
        created_at_ms=created_at_ms,
        updated_at_ms=updated_at_ms,
        source=str(meta.get("source") or DEFAULT_SOURCE),
        model_provider=str(meta.get("model_provider") or DEFAULT_PROVIDER),
        cwd=str(meta.get("cwd") or ""),
        title=title,
        first_user_message=first_user_message[:4000],
        cli_version=str(meta.get("cli_version") or ""),
        model=model,
        reasoning_effort=reasoning_effort,
        has_user_event=has_user_event,
    )


def parse_timestamp_ms(value: object) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(parsed.timestamp() * 1000)


def message_text(payload: dict) -> str:
    pieces: list[str] = []
    for item in payload.get("content") or []:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if isinstance(text, str):
            pieces.append(text)
    return "\n".join(pieces).strip()


def meaningful_user_message(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if stripped.startswith("<environment_context>"):
        return False
    return True


def make_title(text: str) -> str:
    collapsed = re.sub(r"\s+", " ", text).strip()
    return collapsed[:240]


def backup_database(conn: sqlite3.Connection, codex_home: Path, state_db: Path) -> Path:
    backup_dir = (
        codex_home
        / "session-sync-backups"
        / datetime.now().strftime("%Y%m%d-%H%M%S")
    )
    backup_dir.mkdir(parents=True, exist_ok=False)
    backup_path = backup_dir / state_db.name
    backup = sqlite3.connect(backup_path)
    try:
        conn.backup(backup)
    finally:
        backup.close()

    session_index = codex_home / "session_index.jsonl"
    if session_index.exists():
        shutil.copy2(session_index, backup_dir / "session_index.jsonl")

    print(f"Backup written: {backup_path}")
    return backup_path


def post_write_checks(
    *,
    conn: sqlite3.Connection,
    provider: str,
    normalize_provider: bool,
    rollout_ids: set[str],
    before_thread_count: int,
) -> None:
    after_thread_count = conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0]
    if after_thread_count < before_thread_count:
        raise RuntimeError(
            f"refusing to commit: thread count decreased "
            f"from {before_thread_count} to {after_thread_count}"
        )

    missing_rollouts = [
        thread_id
        for thread_id in rollout_ids
        if conn.execute("SELECT 1 FROM threads WHERE id = ?", (thread_id,)).fetchone()
        is None
    ]
    if missing_rollouts:
        raise RuntimeError(
            "refusing to commit: rollout ids missing from index after merge: "
            + ", ".join(missing_rollouts[:5])
        )

    if normalize_provider:
        remaining = conn.execute(
            "SELECT COUNT(*) FROM threads WHERE model_provider != ?",
            (provider,),
        ).fetchone()[0]
        if remaining:
            raise RuntimeError(
                f"refusing to commit: {remaining} rows still use another provider"
            )


def insert_thread(
    conn: sqlite3.Connection,
    rollout: Rollout,
    normalized_provider: str | None,
) -> None:
    provider = normalized_provider or rollout.model_provider
    conn.execute(
        """
        INSERT INTO threads (
          id, rollout_path, created_at, updated_at, source, model_provider, cwd,
          title, sandbox_policy, approval_mode, tokens_used, has_user_event,
          archived, archived_at, git_sha, git_branch, git_origin_url,
          cli_version, first_user_message, agent_nickname, agent_role,
          memory_mode, model, reasoning_effort, agent_path,
          created_at_ms, updated_at_ms, thread_source
        )
        VALUES (
          ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, NULL, NULL, NULL, NULL,
          ?, ?, NULL, NULL, ?, ?, ?, NULL, ?, ?, NULL
        )
        """,
        (
            rollout.id,
            str(rollout.path),
            rollout.created_at,
            rollout.updated_at,
            rollout.source,
            provider,
            rollout.cwd,
            rollout.title,
            DEFAULT_SANDBOX_POLICY,
            DEFAULT_APPROVAL_MODE,
            rollout.has_user_event,
            rollout.archived,
            rollout.cli_version,
            rollout.first_user_message,
            DEFAULT_MEMORY_MODE,
            rollout.model,
            rollout.reasoning_effort,
            rollout.created_at_ms,
            rollout.updated_at_ms,
        ),
    )


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
