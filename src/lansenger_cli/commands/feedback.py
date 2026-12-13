import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

import typer
from rich import print as rprint

from lansenger_cli.utils import is_json_output

app = typer.Typer(help="Record and triage CLI feedback (local only, no API call)")

STATUSES = ("pending", "done", "rejected", "deferred")
MAX_SUGGESTION_LENGTH = 8000

_CREDENTIAL_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----", re.IGNORECASE),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(
        r"\b(?:app[_-]?secret|app[_-]?token|user[_-]?token|access[_-]?token|"
        r"refresh[_-]?token|password|session[_-]?id|api[_-]?key)\b\s*[:=]\s*\S{4,}",
        re.IGNORECASE,
    ),
)


def feedback_path() -> Path:
    override = os.environ.get("LANSENGER_FEEDBACK_FILE", "")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "lansenger" / "feedback.jsonl"


def _default_feedback_path() -> Path:
    return Path.home() / ".config" / "lansenger" / "feedback.jsonl"


def _secure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path == _default_feedback_path():
        os.chmod(path.parent, 0o700)


def _open_private(path: Path, flags: int) -> int:
    _secure_parent(path)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags | nofollow, 0o600)
    if hasattr(os, "fchmod"):
        os.fchmod(fd, 0o600)
    else:
        os.chmod(path, 0o600)
    return fd


def _load(path: Path) -> tuple[list[dict], int]:
    if not path.exists():
        return [], 0
    records_by_id: dict[str, dict] = {}
    order: list[str] = []
    skipped = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            if isinstance(rec, dict) and rec.get("id") and isinstance(rec.get("suggestion"), str):
                rec_id = rec["id"]
                if rec_id not in records_by_id:
                    order.append(rec_id)
                    records_by_id[rec_id] = rec
                else:
                    records_by_id[rec_id].update(rec)
            else:
                skipped += 1
        except (json.JSONDecodeError, TypeError):
            skipped += 1
    return [records_by_id[rec_id] for rec_id in order], skipped


def _new_id(existing: set[str]) -> str:
    while True:
        candidate = f"fb-{datetime.now(timezone.utc):%y%m%d}-{uuid.uuid4().hex[:6]}"
        if candidate not in existing:
            return candidate


def _append(path: Path, rec: dict) -> None:
    fd = _open_private(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _emit(payload: dict, human: str) -> None:
    if is_json_output():
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        rprint(human)


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _validate_suggestion(text: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        _emit({"ok": False, "error": {"code": "FEEDBACK_EMPTY", "message": "suggestion text is empty"}},
              "[red]Suggestion text is empty.[/red]")
        raise SystemExit(1)
    if len(cleaned) > MAX_SUGGESTION_LENGTH:
        _emit(
            {
                "ok": False,
                "error": {
                    "code": "FEEDBACK_TOO_LONG",
                    "message": f"suggestion exceeds {MAX_SUGGESTION_LENGTH} characters",
                },
            },
            f"[red]Suggestion exceeds {MAX_SUGGESTION_LENGTH} characters.[/red]",
        )
        raise SystemExit(1)
    if "\x00" in cleaned:
        _emit({"ok": False, "error": {"code": "FEEDBACK_INVALID", "message": "NUL byte is not allowed"}},
              "[red]Suggestion contains a NUL byte.[/red]")
        raise SystemExit(1)
    if any(pattern.search(cleaned) for pattern in _CREDENTIAL_PATTERNS):
        _emit(
            {
                "ok": False,
                "error": {
                    "code": "FEEDBACK_CREDENTIAL_REJECTED",
                    "message": "remove tokens, passwords, session IDs, or private keys from feedback",
                },
            },
            "[red]Credential-like content is not allowed in feedback.[/red]",
        )
        raise SystemExit(1)
    return cleaned


def _validate_optional_text(text: str) -> str:
    return _validate_suggestion(text) if text.strip() else ""


@app.command("add")
def add_feedback(
    text: str = typer.Argument(help="Suggestion text"),
    by: str = typer.Option("", "--by", help="Author (agent/human name)"),
    context: str = typer.Option("", "--context", help="When/where the suggestion came from"),
):
    """Append a suggestion to the local JSONL feedback file."""
    text = _validate_suggestion(text)
    by = _validate_optional_text(by)
    context = _validate_optional_text(context)
    path = feedback_path()
    records, _ = _load(path)
    existing = {r["id"] for r in records}
    digest = _fingerprint(text)
    for rec in records:
        if rec.get("fingerprint") == digest and rec.get("status") == "pending":
            _emit(
                {"ok": False, "reason": "duplicate", "id": rec["id"], "status": rec.get("status")},
                f"[yellow]Duplicate[/yellow] pending suggestion: {rec['id']}",
            )
            raise SystemExit(1)
    rec = {
        "id": _new_id(existing),
        "ts": datetime.now(timezone.utc).isoformat(),
        "status": "pending",
        "by": by,
        "context": context,
        "suggestion": text,
        "fingerprint": digest,
    }
    _append(path, rec)
    _emit({"ok": True, "id": rec["id"], "status": rec["status"], "file": str(path)}, f"Recorded {rec['id']} → {path}")


@app.command("list")
def list_feedback(status: str = typer.Option("", "--status", help="pending|done|rejected|deferred|all")):
    """List suggestions, optionally filtered by status."""
    if status and status != "all" and status not in STATUSES:
        _emit(
            {
                "ok": False,
                "error": {
                    "code": "INVALID_FEEDBACK_STATUS",
                    "message": f"expected {', '.join(STATUSES)} or all",
                },
            },
            f"[red]Invalid status:[/red] {status} (expected {', '.join(STATUSES)})",
        )
        raise SystemExit(1)
    path = feedback_path()
    records, skipped = _load(path)
    if status and status != "all":
        records = [r for r in records if (r.get("status") or "pending") == status]
    counts = {s: 0 for s in STATUSES}
    for rec in _load(path)[0]:
        counts[rec.get("status") or "pending"] = counts.get(rec.get("status") or "pending", 0) + 1
    if is_json_output():
        print(json.dumps({"ok": True, "file": str(path), "count": len(records), "counts": counts,
                          "skipped": skipped, "items": records}, ensure_ascii=False, indent=2))
        return
    if not records:
        rprint("[yellow]No suggestions.[/yellow]")
        return
    for rec in records:
        rprint(f"{rec['id']}  [bold]{rec.get('status', 'pending')}[/bold]  {rec.get('suggestion', '')[:100]}")


@app.command("resolve")
def resolve_feedback(
    feedback_id: str = typer.Argument(help="Feedback id"),
    status: str = typer.Option(..., "--status", help="done|rejected|deferred"),
    note: str = typer.Option("", "--note", help="Resolution note"),
):
    """Update a suggestion's status."""
    if status not in ("done", "rejected", "deferred"):
        _emit(
            {
                "ok": False,
                "error": {
                    "code": "INVALID_FEEDBACK_STATUS",
                    "message": "expected done, rejected, or deferred",
                },
            },
            f"[red]Invalid status:[/red] {status} (expected done, rejected, deferred)",
        )
        raise SystemExit(1)
    note = _validate_optional_text(note)
    path = feedback_path()
    records, _ = _load(path)
    target = next((r for r in records if r["id"] == feedback_id), None)
    if target is None:
        _emit({"ok": False, "error": {"code": "FEEDBACK_NOT_FOUND", "message": feedback_id}},
              f"[red]Not found:[/red] {feedback_id}")
        raise SystemExit(1)
    updated = dict(target)
    updated["status"] = status
    updated["note"] = note
    updated["resolved_ts"] = datetime.now(timezone.utc).isoformat()
    _append(path, updated)
    _emit({"ok": True, "id": feedback_id, "status": status, "file": str(path)},
          f"Resolved {feedback_id} → {status}")
