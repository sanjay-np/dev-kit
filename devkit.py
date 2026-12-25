#!/usr/bin/env python3
"""dev-kit: a project's development knowledge base and persistent todo list, on disk.

Layout (KB root: <repo-root>/docs/dev-kit, override with DEV_KIT_DIR):
  STATUS.md              ephemeral: what changed, in progress, blockers, exact next step
  TASKS.md               persistent todo list: ## Open / ## Done, stable task IDs, dated, with evidence
  sessions/YYYY-MM-DD.md append-only session log: progress, findings, hypotheses, handoffs
  knowledge/<topic>.md   durable facts: architecture, design, security, production, setup,
                         conventions, gotchas (+ any topic you add)
  decisions/NNNN-slug.md ADRs; superseded ones are marked, never deleted

Stdlib only, Python 3.8+. Run `devkit.py -h` or `devkit.py <cmd> -h`.
Every command holds an exclusive lock, so parallel agents/sessions can't lose each other's writes.
"""
import argparse
import contextlib
import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from collections import Counter, defaultdict
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: no locking, single-writer use only
    fcntl = None

KB_REL = Path("docs/dev-kit")
TASK_ID = r"T-[0-9a-f]{16}(?![\w-])"
HYPOTHESIS_ID = r"H-[0-9a-f]{16}(?![\w-])"
PENDING_CHANGE = Path(".devkit/pending.json")
EVENT_MARKER = re.compile(r" <!-- devkit event (?P<id>[0-9a-f]{32}) (?P<request>[0-9a-f]{64}) -->$")

# Topic files seeded by `init`: (title, purpose, sections). Sections give every fact an obvious home.
TOPICS = {
    "architecture": ("Architecture", "How the system is put together.",
                     ["Overview", "Components", "Data flow", "Data model", "Integrations & external services",
                      "Tech stack & key dependencies"]),
    "design": ("Design", "Product, UX and API design rules the code must respect.",
               ["Product & UX principles", "UI / design system", "API design", "Naming & domain language"]),
    "security": ("Security", "How the system is protected. Record WHERE secrets live, never their values.",
                 ["Authentication & authorization", "Secrets & credentials (locations only)",
                  "Data protection & PII", "Threat model & known risks", "Dependencies & vulnerabilities"]),
    "production": ("Production", "Environments, deploys and operating the live system.",
                   ["Environments", "Deploy & release", "Infrastructure", "Configuration & env vars",
                    "Monitoring, logs & alerts", "Runbooks & incidents"]),
    "setup": ("Setup", "Getting a working dev environment from a clean machine.",
              ["Prerequisites", "Install", "Run locally", "Test"]),
    "conventions": ("Conventions", "How code is written, reviewed and shipped here.",
                    ["Code style", "Project structure", "Git & review workflow", "Testing"]),
    "gotchas": ("Gotchas", "Traps that look like they should work but don't, and the workaround.", []),
}

# Text that looks like a live credential is refused everywhere: the KB is committed and shared.
# Token shapes that are secrets no matter the context:
SECRET_PATTERNS = [
    r"AKIA[0-9A-Z]{16}", r"-----BEGIN [A-Z ]*PRIVATE KEY", r"\bgh[pousr]_[A-Za-z0-9]{20,}",
    r"\bgithub_pat_[A-Za-z0-9_]{20,}", r"\bsk-[A-Za-z0-9_-]{20,}", r"\bxox[abprs]-[A-Za-z0-9-]{10,}",
    r"\beyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}",
]
# `password: X` style, including prefixed names (DB_PASSWORD) and quoted or Markdown-styled ones.
# Blocked only when X looks like a value, not a description or a reference.
KV_RE = re.compile(r"(?i)(?<![\w-])([\w-]*(?:password|passwd|pwd|secret|token|(?:api|private|access|secret)[_-]?key))"
                   r"['\"`*]*\s*[:=]\**\s*['\"]?([^\s'\",;]+)")
REFERENCE_RE = re.compile("|".join([
    r"[A-Z][A-Z0-9_]*",                             # ENV_VAR_NAME
    r"[A-Za-z][a-z]*(?:-[a-z]+)*",                  # plain words: required, bcrypt-hashed, Bearer
    r"[<\[{].*",                                    # <placeholder>, [redacted], {{template}}
    r"\$[({]?[A-Za-z_].*",                          # $VAR, ${VAR}, $(command)
    r"[A-Za-z_][\w.]*[\[(].*",                      # os.environ[...], getenv(...)
    r"(?:arn:|[a-z][a-z0-9+-]*://).*",              # arn:aws:secretsmanager:..., op://vault/item
    r"(?:\.|[A-Za-z_-]+\.)(?:[\w-]+\.)*[A-Za-z_-]+",  # settings.DB_PASSWORD, config.oauth2.secret, .npmrc
    r"[\w.-]+\.(?:pem|key|p8|p12|pfx|jks|json|ya?ml|toml|env)",  # key and config files
]))
URL_CRED_RE = re.compile(r"://[^/\s:@]+:([^/\s@]+)@([^/\s:]+)")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "host.docker.internal"}


def find_git_root(cwd):
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, check=True,
                             encoding="utf-8", errors="surrogateescape").stdout.strip()
        return Path(top).resolve()
    except (OSError, subprocess.CalledProcessError):
        return None


def find_root(cwd, git_root) -> Path:
    env = os.environ.get("DEV_KIT_DIR")
    if env:
        return (cwd / env).resolve()
    for d in [cwd, *cwd.parents]:
        if (d / KB_REL / "TASKS.md").exists():
            return d / KB_REL
        if d == git_root or (d / ".git").exists():
            return d / KB_REL
    return cwd / KB_REL


CWD = Path.cwd().resolve()
GIT_ROOT = find_git_root(CWD)
ROOT = find_root(CWD, GIT_ROOT)
PROJECT = (GIT_ROOT or CWD) if os.environ.get("DEV_KIT_DIR") else ROOT.parent.parent
TODAY = dt.date.today().isoformat()


def now() -> str:
    return dt.datetime.now().strftime("%H:%M")


def need_kb(*, suggest_init=True):
    if not (ROOT / "TASKS.md").exists():
        hint = " Run: devkit.py init" if suggest_init else ""
        sys.exit(f"No dev-kit at {ROOT}.{hint}")


def _is_value(v: str) -> bool:
    """True if v looks like an actual credential rather than prose or a pointer to one.

    When unsure, say yes: a refused note can be reworded, but a committed secret has to be rotated."""
    if len(v) < 6 or not re.search(r"\w", v):
        return False
    v = v.strip("`*").rstrip(".)`*")                     # Markdown styling, end of sentence
    if re.search(r"[./]", v):
        v = re.sub(r"(?::|#L)\d+$", "", v)               # config/auth.py:12
    if REFERENCE_RE.fullmatch(v):
        return False
    # vault/path or a file path. Base64 keys contain slashes too, but mix capitals and digits.
    return "/" not in v or any(re.search(r"[A-Z]", s) and re.search(r"\d", s) for s in v.split("/"))


def secret_reason(t: str):
    for p in SECRET_PATTERNS:
        if re.search(p, t):
            return "a token/key shape"
    for m in KV_RE.finditer(t):
        if _is_value(m.group(2)):
            return f"'{m.group(1)}' followed by a literal value"
    for m in URL_CRED_RE.finditer(t):
        pw, host = m.groups()
        if pw[0] not in "${<" and host.lower() not in LOCAL_HOSTS:
            return "a URL with an embedded password for a non-local host"
    return None


def guard(*texts):
    for t in texts:
        why = t and secret_reason(t)
        if why:
            sys.exit(f"refused: text contains {why}. The kit is committed and shared: record where the secret "
                     "lives (env var name, vault path, secret-manager key), not its value.")


def one_line(s):
    """Collapse whitespace so user text can't break the line-based file formats."""
    return " ".join(s.split()) if s else s


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def read(p: Path) -> str:
    """Kit files are committed and shared, so they are UTF-8 whatever this machine's locale is."""
    try:
        return p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        sys.exit(f"{p} is not valid UTF-8. Convert it to UTF-8, then retry.")


def save(p: Path, text: str):
    """Atomic write: a crash mid-write never leaves a truncated file."""
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".devkit-tmp-{uuid.uuid4().hex}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as output:
            output.write(text)
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)


@contextlib.contextmanager
def locked():
    """Serialize all commands on this kit. The lock lives in the temp dir, not the repo."""
    key = hashlib.sha1(str(ROOT.resolve()).encode()).hexdigest()[:12]
    with open(Path(tempfile.gettempdir()) / f"devkit-{key}.lock", "w") as f:
        if fcntl:
            fcntl.flock(f, fcntl.LOCK_EX)
        yield


def write_if_missing(p: Path, text: str):
    if not p.exists():
        save(p, text)
        print(f"created {p.relative_to(ROOT.parent) if ROOT.parent in p.parents else p}")


def append_session(line: str):
    p = ROOT / "sessions" / f"{TODAY}.md"
    write_if_missing(p, f"# Session log {TODAY}\n\n")
    with p.open("a", encoding="utf-8", newline="\n") as f:
        f.write(line.rstrip() + "\n")


def ignore_pending_change():
    ignore = ROOT / ".gitignore"
    text = read(ignore) if ignore.exists() else ""
    entries = [entry for entry in ("/.devkit/", ".devkit-tmp-*") if entry not in text.splitlines()]
    if entries:
        newline = "\n" if text and not text.endswith("\n") else ""
        save(ignore, text + newline + "\n".join(entries) + "\n")


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest() if text is not None else None


def request_signature(a):
    args = {key: value for key, value in vars(a).items() if key != "f"}
    return digest(json.dumps(args, sort_keys=True))


def read_pending_change(path):
    try:
        change = json.loads(read(path))
        fields = ("target", "contents", "event", "id", "day", "request", "reply")
        if not all(isinstance(change[field], str) for field in fields):
            raise ValueError("invalid fields")
        if change["target"] not in ("TASKS.md", "STATUS.md") or not re.fullmatch(r"[0-9a-f]{32}", change["id"]):
            raise ValueError("invalid target or event ID")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", change["day"]):
            raise ValueError("invalid event date")
        if not re.fullmatch(r"[0-9a-f]{64}", change["request"]):
            raise ValueError("invalid request digest")
        if change["before"] is not None and not re.fullmatch(r"[0-9a-f]{64}", change["before"]):
            raise ValueError("invalid original file digest")
        return change
    except (KeyError, ValueError, TypeError) as error:
        sys.exit(f"Cannot read pending change at {path}: {error}")


def finish_change(change):
    """Replay one pending state change and append its audit event exactly once under the kit lock."""
    target = ROOT / change["target"]
    current = digest(read(target)) if target.exists() else None
    if current != digest(change["contents"]):
        if current != change["before"]:
            sys.exit(f"Cannot recover {target.name}: the file changed after the write started. "
                     f"Review {ROOT / PENDING_CHANGE} against the current file and branch.")
        save(target, change["contents"])

    marker = f' <!-- devkit event {change["id"]} {change["request"]} -->'
    day = change["day"]
    log = ROOT / "sessions" / f"{day}.md"
    text = read(log) if log.exists() else f"# Session log {day}\n\n"
    if marker + "\n" not in text:
        newline = "\n" if text and not text.endswith("\n") else ""
        save(log, text + newline + change["event"].rstrip() + marker + "\n")
    (ROOT / PENDING_CHANGE).unlink()


def write_change(a, target, before, contents, event, reply, *, event_id=None):
    """Keep enough state to finish a write after interruption without repeating its audit event."""
    ignore_pending_change()
    contents = contents.replace("\r\n", "\n").replace("\r", "\n")
    event = event.replace("\r\n", "\n").replace("\r", "\n")
    change = {"target": target, "before": digest(before), "contents": contents, "event": event,
              "id": event_id or uuid.uuid4().hex, "day": TODAY, "request": request_signature(a), "reply": reply}
    save(ROOT / PENDING_CHANGE, json.dumps(change) + "\n")
    finish_change(change)
    print(reply)


def recorded_request(event_id):
    for path in sorted((ROOT / "sessions").glob("*.md"), reverse=True):
        for line in read(path).splitlines():
            match = EVENT_MARKER.search(line)
            if match and match["id"] == event_id:
                return match["request"]
    return None


def topic_template(key: str) -> str:
    title, purpose, sections = TOPICS.get(key, (key.replace("-", " ").title(), "", []))
    out = f"# {title}\n\n" + (f"_{purpose}_\n\n" if purpose else "")
    return out + "".join(f"## {s}\n\n" for s in sections)


def bullets(text: str) -> int:
    return sum(1 for l in text.splitlines() if l.lstrip().startswith("- "))


# ---------------------------------------------------------------- init / load

def warn_ignored_kit():
    tasks = str(ROOT / "TASKS.md")
    if git("check-ignore", tasks):  # ask without -v first: with it, Git also reports a matching ! exception
        rule = (git("check-ignore", "-v", tasks) or "").split("\t")[0]
        print(f"Git ignores this kit ({rule}), so its notes exist only on this machine. "
              "To commit them, add an exception for the kit to .gitignore.", file=sys.stderr)


def cmd_init(a):
    write_if_missing(ROOT / "STATUS.md", "# Status (ephemeral — rewritten at each handoff)\n\n"
                                         "_No handoff recorded yet._\n")
    write_if_missing(ROOT / "TASKS.md", "# Tasks\n\n## Open\n\n## Done\n\n")
    for key in TOPICS:
        write_if_missing(ROOT / "knowledge" / f"{key}.md", topic_template(key))
    # Two branches that both add tasks or log lines would otherwise conflict on every merge.
    # Union keeps both sides. The task commands can reconcile copies of the same task.
    write_if_missing(ROOT / ".gitattributes", "TASKS.md merge=union\nsessions/*.md merge=union\n")
    ignore_pending_change()
    (ROOT / "sessions").mkdir(parents=True, exist_ok=True)
    (ROOT / "decisions").mkdir(parents=True, exist_ok=True)
    print(f"dev-kit ready at {ROOT}")
    warn_ignored_kit()


def warn_branch_mismatch(status):
    recorded = re.search(r"^Git: branch (\S+) @ (\S+)", status, re.M)
    current = git("rev-parse", "--abbrev-ref", "HEAD") if recorded else None
    if current and recorded.group(1) != current:
        print(f"!!! STATUS.md was written on branch {recorded.group(1)}, but you are on {current}. "
              "Its next step may not apply here.\n")


def numbered_decisions():
    return sorted((ROOT / "decisions").glob("[0-9][0-9][0-9][0-9]-*.md"))


def find_decision(ref):
    """The one record with this number, file name or path; exits if there is none or a merge left several."""
    if re.fullmatch(r"[0-9]+", ref):
        matches = [p for p in numbered_decisions() if int(p.name[:4]) == int(ref)]
    else:
        matches = [p for p in numbered_decisions() if Path(ref).name in (p.name, p.stem)]
    if not matches:
        sys.exit(f"no decision {ref}; see: devkit.py load")
    if len(matches) > 1:
        sys.exit(f"decision {ref} is ambiguous: {', '.join(p.name for p in matches)}. Pass the file name instead.")
    return matches[0]


def warn_ambiguous_decisions():
    counts = Counter(p.name[:4] for p in numbered_decisions())
    ambiguous = [number for number, count in sorted(counts.items()) if count > 1]
    if ambiguous:
        print(f"Decision numbers used more than once ({len(ambiguous)}): {', '.join(ambiguous[:BRIEF_ITEMS])}. "
              "Refer to those records by file name.", file=sys.stderr)


def decision_summary(p):
    txt = read(p)
    status = re.search(r"^Status:\s*(.+)$", txt, re.M)
    todo = "  <- unfinished: still has TODO" if re.search(r"^TODO", txt, re.M) else ""
    return f"{p.name}  [{status.group(1) if status else '?'}]{todo}"


CONFLICT_RE = re.compile(r"^<{7}(?: (?P<ours_name>[^\n]*))?\n(?P<ours>.*?)(?:^\|{7}[^\n]*\n.*?)?"
                         r"^={7}\n(?P<theirs>.*?)^>{7}(?: (?P<theirs_name>[^\n]*))?(?:\n|\Z)", re.M | re.S)
LOGGED_HANDOFF_RE = re.compile(
    rf"^- changed: (?P<changed>.*?)\n- in progress: (?P<progress>.*?)\n- blockers: (?P<blockers>.*?)\n"
    rf"- next(?: \((?P<task>{TASK_ID})\))?: (?P<next>.*?)"
    r"(?= <!-- devkit event |\n- \d{2}:\d{2} |\n- changed: |\n+### Handoff |\s*\Z)", re.M | re.S)
HANDOFF_FIELDS = {"Next step": "next", "Blockers": "blockers", "In progress": "progress",
                  "Changed this session": "changed"}


def split_status(status):
    """-> (text above the first heading, {heading: text})."""
    pieces = re.split(r"^## ([^\n]+)\n", status, flags=re.M)
    return pieces[0], dict(zip(pieces[1::2], pieces[2::2]))


def logged_handoffs(day, minute):
    log = ROOT / "sessions" / f"{day}.md"
    text = read(log) if log.exists() else ""
    found = []
    for match in LOGGED_HANDOFF_RE.finditer(text):
        # A union merge leaves one heading above two handoffs from the same minute: use the nearest one.
        headings = re.findall(r"^### Handoff (\d{2}:\d{2})", text[:match.start()], re.M)
        if headings and headings[-1] == minute:
            found.append(match)
    return found


def conflicted_handoffs(status):
    """-> [(side, lines)] for the two handoffs in a conflicted STATUS.md, or [] without a conflict.

    Sections that Git merged cleanly mix the two handoffs, so take each one whole from the session log."""
    conflict = CONFLICT_RE.search(status)
    if not conflict:
        return []
    sides = []
    for side in ("ours", "theirs"):
        metadata, sections = split_status(CONFLICT_RE.sub(lambda m: m[side], status))
        lines = [line for line in metadata.splitlines() if line.startswith(("Last handoff: ", "Git: "))]
        stamp = re.search(r"^Last handoff: (\d{4}-\d{2}-\d{2}) (\d{2}:\d{2})$", metadata, re.M)
        logged = logged_handoffs(*stamp.groups()) if stamp else []
        if logged:
            entry = max(logged, key=lambda m: sum(one_line(m[key]) == one_line(sections.get(field, ""))
                                                  for field, key in HANDOFF_FIELDS.items()))
            if entry["task"]:
                lines.append(f"Task: {entry['task']}")
            lines += [f"{field}: {one_line(entry[key])}" for field, key in HANDOFF_FIELDS.items()]
        else:
            lines.append("No matching handoff in sessions/. Read STATUS.md.")
        sides.append((conflict[f"{side}_name"] or side, lines))
    return sides


def print_conflicted_handoffs(sides):
    print("!!! STATUS.md has unresolved merge conflicts. Both handoffs are below. "
          "After choosing the next step, run `handoff` to replace the file.\n")
    for side, lines in sides:
        print_preview(f"Handoff from {side}", lines, "Read sessions/ for the full handoff.")


BRIEF_ITEMS = 10
BRIEF_WIDTH = 240


def print_preview(title, lines, hint, *, omitted=False):
    print(f"=== {title}")
    truncated = omitted or len(lines) > BRIEF_ITEMS
    for line in lines[:BRIEF_ITEMS]:
        if len(line) > BRIEF_WIDTH:
            line = line[:BRIEF_WIDTH - 1] + "…"
            truncated = True
        print(line)
    if not lines:
        print("(none)")
    if truncated:
        print(f"(preview truncated) {hint}")
    print()


def load_brief(tail, requested_task):
    need_kb(suggest_init=False)
    print(f"=== dev-kit: {ROOT}\n")
    status_path = ROOT / "STATUS.md"
    status = read(status_path) if status_path.is_file() else ""
    conflicts = conflicted_handoffs(status)
    metadata, sections = split_status("" if conflicts else status)
    linked_task = re.search(rf"^Task: ({TASK_ID})$", metadata, re.M)
    handoff_task = linked_task.group(1) if linked_task else None
    selected_task = requested_task or handoff_task
    warn_branch_mismatch(metadata)
    handoff = [line for line in metadata.splitlines() if line.startswith(("Last handoff: ", "Git: ", "Task: "))]
    if not requested_task or requested_task == handoff_task:
        handoff.extend(f"{field}: {one_line(sections[field])}" for field in HANDOFF_FIELDS
                       if sections.get(field, "").strip())
    elif handoff:
        handoff.append("The latest handoff has a different focus. Read STATUS.md for its details.")
    if conflicts:
        print_conflicted_handoffs(conflicts)
    else:
        print_preview("Handoff", handoff, "Read STATUS.md for the full handoff.")

    op, dn = read_tasks()
    warn_task_repairs(op, dn)
    entries = list(session_entries())
    hypotheses, resolved = hypothesis_state(entries)
    warn_ambiguous_hypotheses(hypotheses)
    focus = None
    if requested_task:
        focus = find_task(requested_task, op + dn)
    elif handoff_task:
        matches = [line for line in op + dn if tid_of(line) == handoff_task]
        if len(matches) == 1:
            focus = matches[0]
        else:
            print(f"Handoff task {handoff_task} is missing or ambiguous. Check TASKS.md.", file=sys.stderr)
    if focus:
        print_task_focus(focus, entries)
    if not requested_task:
        print_preview("Open tasks", [line for line in op if TASK_RE.match(line)],
                      "Run `task list --read-only` to see all open tasks.")

    opened = unresolved_hypotheses(hypotheses, resolved, selected_task if focus else None)
    if focus and not requested_task:
        nearby = set(opened)
        opened.extend(entry for entry in unresolved_hypotheses(hypotheses, resolved) if entry not in nearby)
    if opened:
        print_preview("Unresolved hypotheses", [f"{day} {line[2:]}" for day, line in opened],
                      "Search for a hypothesis ID or read sessions/ for its history.")

    if focus and tail:
        history = task_history(selected_task, entries)
        count = min(tail, BRIEF_ITEMS)
        print_preview("Recent task history", history[-count:],
                      f"Run `task show {selected_task} --read-only` for the full history.", omitted=len(history) > count)
    logs = sorted((ROOT / "sessions").glob("*.md")) if tail and not focus else []
    if logs:
        count = min(tail, BRIEF_ITEMS)
        path = logs[-1]
        recent = read(path).splitlines()[-(count + 1):]
        print_preview(f"Last session log: {path.name}",
                      [EVENT_MARKER.sub("", line) for line in recent[-count:]],
                      f"Read sessions/{path.name} for the full log.", omitted=len(recent) > count)

    topics = sorted(p.stem for p in (ROOT / "knowledge").glob("*.md"))
    print_preview("Knowledge topics (`show TOPIC`)", topics, "Browse knowledge/ for all topics.")
    warn_ambiguous_decisions()
    decisions = sorted((ROOT / "decisions").glob("*.md"), reverse=True)
    print_preview("Decisions", [decision_summary(p) for p in decisions[:BRIEF_ITEMS]],
                  "Browse decisions/ for the full records.", omitted=len(decisions) > BRIEF_ITEMS)


def cmd_load(a):
    """Everything a new session should read first (knowledge is indexed, not dumped)."""
    if a.brief:
        return load_brief(a.tail, a.task)
    need_kb()
    heal_tasks()
    print(f"=== dev-kit: {ROOT}\n")
    status = read(ROOT / "STATUS.md")
    conflicts = conflicted_handoffs(status)
    if conflicts:
        print_conflicted_handoffs(conflicts)
    else:
        status = status.split("\n## Open tasks at handoff")[0]  # live list follows
        print(status.strip(), "\n")
        warn_branch_mismatch(status)
    print("=== Open tasks")
    print("\n".join(open_tasks()) or "(none)", "\n")
    logs = sorted((ROOT / "sessions").glob("*.md")) if a.tail else []
    if logs:
        lines = read(logs[-1]).splitlines()
        print(f"=== Last session log: {logs[-1].name} (last {a.tail} lines)")
        print("\n".join(EVENT_MARKER.sub("", line) for line in lines[-a.tail:]), "\n")
    hypotheses, resolved = hypothesis_state(session_entries())
    warn_ambiguous_hypotheses(hypotheses)
    hyp = unresolved_hypotheses(hypotheses, resolved)
    if hyp:
        print("=== Unresolved hypotheses (log --kind confirmed|refuted --resolves ID)")
        print("\n".join(line for _, line in hyp), "\n")
    print("=== Knowledge (entries per topic; read the ones relevant to your task with `show <topic>`)")
    for p in sorted((ROOT / "knowledge").glob("*.md")):
        txt = read(p)
        n = bullets(txt)
        dates = re.findall(r"_\((\d{4}-\d{2}-\d{2})", txt)
        info = "<- empty" if n == 0 else f"latest entry {max(dates)}" if dates else ""
        print(f"  {p.stem:<14} {n:>3} entries   {info}")
    warn_ambiguous_decisions()
    decs = sorted((ROOT / "decisions").glob("*.md"))
    if decs:
        print("\n=== Decisions")
        for p in decs:
            print(f"  {decision_summary(p)}")
    stale = stale_refs()
    if stale:
        print(f"\n=== {len(stale)} knowledge line(s) point at missing paths, npm scripts or make targets: run `check`")


# ---------------------------------------------------------------- session log

LOG_ENTRY_RE = re.compile(rf"^- \d{{2}}:\d{{2}} (?:\[(?P<kind>[A-Z]+)(?: (?P<hypothesis>{HYPOTHESIS_ID}))?\] )?"
                          rf"(?:\((?P<task>{TASK_ID})\) )?(?P<message>.*)$")


def session_entries():
    for p in sorted((ROOT / "sessions").glob("*.md")):
        for line in read(p).splitlines():
            yield p.stem, EVENT_MARKER.sub("", line)


def hypothesis_state(entries):
    hypotheses = defaultdict(dict)
    resolved = set()
    for day, line in entries:
        match = LOG_ENTRY_RE.match(line)
        if not match or not match["hypothesis"]:
            continue
        hid = match["hypothesis"]
        if match["kind"] == "HYPOTHESIS":
            hypotheses[hid][(day, line)] = match["task"]
        elif match["kind"] in ("CONFIRMED", "REFUTED"):
            resolved.add(hid)
    return hypotheses, resolved


def warn_ambiguous_hypotheses(hypotheses):
    ambiguous = [hid for hid, records in hypotheses.items() if len(records) > 1]
    if ambiguous:
        sample = ", ".join(ambiguous[:BRIEF_ITEMS])
        print(f"Ambiguous hypothesis IDs in sessions/ ({len(ambiguous)}): {sample}. Their resolution needs review.",
              file=sys.stderr)


def unresolved_hypotheses(hypotheses, resolved, task=None):
    return [entry for hid, records in hypotheses.items() if hid not in resolved and len(records) == 1
            for entry, linked in records.items() if task is None or linked == task]


def cmd_log(a):
    need_kb()
    a.text = one_line(a.text)
    guard(a.text)
    if a.resolves and a.kind not in ("confirmed", "refuted"):
        sys.exit("--resolves only goes with --kind confirmed or --kind refuted")
    if a.kind == "hypothesis":
        tag = f"[HYPOTHESIS H-{uuid.uuid4().hex[:16]}] "
    elif a.kind in ("confirmed", "refuted"):
        if a.resolves:
            hypotheses, resolved = hypothesis_state(session_entries())
            matches = hypotheses.get(a.resolves)
            if not matches:
                sys.exit(f"no hypothesis {a.resolves}; see `load --brief` for open hypotheses")
            if len(matches) > 1:
                sys.exit(f"hypothesis {a.resolves} is ambiguous; review sessions/ before resolving it")
            if a.resolves in resolved:
                sys.exit(f"{a.resolves} is already resolved")
            linked = next(iter(matches.values()))
            if linked and a.task and a.task != linked:
                sys.exit(f"hypothesis {a.resolves} belongs to {linked}, not {a.task}")
            a.task = a.task or linked
        tag = f"[{a.kind.upper()}{' ' + a.resolves if a.resolves else ''}] "
    else:
        tag = f"[{a.kind.upper()}] "
    if a.task:
        op, dn = read_tasks()
        find_task(a.task, op + dn)
        tag += f"({a.task}) "
    append_session(f"- {now()} {tag}{a.text}")
    print(f"logged to sessions/{TODAY}.md: {tag.strip() or 'progress'}")


# ---------------------------------------------------------------- tasks

TASK_RE = re.compile(rf"^- \[([ ~x])\] (?:~~)?({TASK_ID})")
DONE_RE = re.compile(rf"^- \[x\] ({TASK_ID}) (.*?) · done (\d{{4}}-\d{{2}}-\d{{2}}) · evidence: (.*)$")
DROP_RE = re.compile(rf"^- \[x\] ~~({TASK_ID}) (.*?)~~ · dropped (\d{{4}}-\d{{2}}-\d{{2}}) · reason: (.*)$")
DONE_EVENT_RE = re.compile(rf"^- (\d{{2}}:\d{{2}}) task done ({TASK_ID}); evidence: (.*)$")


def read_tasks(text=None):
    """-> (open_lines, done_lines). Non-task lines inside a section are kept in place."""
    text = read(ROOT / "TASKS.md") if text is None else text
    op, dn, cur = [], [], None
    for l in text.splitlines():
        if l.strip() == "## Open":
            cur = op
        elif l.strip() == "## Done":
            cur = dn
        elif cur is not None and l.strip():
            cur.append(l)
    return op, dn


def task_text(op, dn):
    return "# Tasks\n\n## Open\n\n" + "".join(l + "\n" for l in op) + "\n## Done\n\n" + "".join(l + "\n" for l in dn)


def tid_of(line):
    m = TASK_RE.match(line)
    return m.group(2) if m else None


def task_key(line):
    """Identify copies of one task by the fields that stay fixed across transitions."""
    m = TASK_RE.match(line)
    if not m:
        return None
    body = line[m.end():].strip()
    added = re.match(rf"(?P<title>.+?) · added (?P<date>\d{{4}}-\d{{2}}-\d{{2}})"
                     rf"(?: · from (?P<parent>{TASK_ID}))?(?=$|~~| · )", body)
    if added:
        return m.group(2), added.group("title"), added.group("date"), added.group("parent")
    return m.group(2), body.split(" · ")[0].rstrip("~"), None, None


def task_repairs(op, dn):
    """Compute repairs for what a git union-merge of two branches can leave behind:
    the same task (id + title) open on one side and done on the other -> done wins;
    the same task open twice -> keep the most advanced state; identical Done copies -> keep one."""
    msgs = []
    dn2, done_keys, done_lines = [], set(), set()
    for l in dn:
        k = task_key(l)
        if k and l in done_lines:
            msgs.append(f"{k[0]} had an identical Done entry twice; kept one copy")
            continue
        if k:
            done_keys.add(k)
            done_lines.add(l)
        if k or l not in dn2:
            dn2.append(l)
    op2, open_at = [], {}
    for l in op:
        k = task_key(l)
        if k and k in done_keys:
            msgs.append(f"{k[0]} is in Done; removed stale open copy")
        elif k and k in open_at:
            i = open_at[k]
            if l.startswith("- [~] ") and not op2[i].startswith("- [~] "):
                op2[i] = l  # in progress beats not started; keep the original position
            msgs.append(f"{k[0]} was open twice; kept the in-progress copy")
        elif not k and l in op2:
            continue
        else:
            if k:
                open_at[k] = len(op2)
            op2.append(l)
    return op2, dn2, msgs


def warn_ambiguous_tasks(op, dn):
    counts = Counter(tid_of(line) for line in op + dn if TASK_RE.match(line))
    ambiguous = [tid for tid, count in sorted(counts.items()) if count > 1]
    if ambiguous:
        sample = ", ".join(ambiguous[:BRIEF_ITEMS])
        print(f"Ambiguous task IDs in TASKS.md ({len(ambiguous)}): {sample}. Review their records before using them.",
              file=sys.stderr)


def warn_task_repairs(op, dn):
    repaired_op, repaired_dn, messages = task_repairs(op, dn)
    if messages:
        print("TASKS.md needs merge repair. `load` reconciles copies of the same task.", file=sys.stderr)
    warn_ambiguous_tasks(repaired_op, repaired_dn)


def heal_tasks():
    op2, dn2, msgs = task_repairs(*read_tasks())
    if msgs:
        save(ROOT / "TASKS.md", task_text(op2, dn2))
        for m in msgs:
            append_session(f"- {now()} tasks healed: {m}")
            print(f"healed TASKS.md: {m}")
    warn_ambiguous_tasks(op2, dn2)


def open_tasks():
    return [l for l in read_tasks()[0] if TASK_RE.match(l)]


def task_history(tid, entries):
    """-> ['YYYY-MM-DD HH:MM text'] for every session-log line that mentions tid."""
    rx = re.compile(rf"(?<![\w-]){re.escape(tid)}(?![\w-])")
    return [f"{day} {line[2:] if line.startswith('- ') else line}" for day, line in entries if rx.search(line)]


def find_task(tid, lines):
    matches = [line for line in lines if tid_of(line) == tid]
    if not matches:
        sys.exit(f"no task {tid}")
    if len(matches) > 1:
        sys.exit(f"task {tid} is ambiguous: {len(matches)} entries in TASKS.md")
    return matches[0]


def task_show(tid, op, dn):
    print(find_task(tid, op + dn))
    kids = [line for line in op + dn if (key := task_key(line)) and key[3] == tid]
    if kids:
        print("\nFollow-up tasks:\n" + "\n".join(kids))
    hist = task_history(tid, session_entries())
    print("\nLog:\n" + ("\n".join(f"  {h}" for h in hist) if hist else "  (no log entries)"))


def print_task_focus(task, entries):
    tid = tid_of(task)
    records = [task]
    completed = DONE_RE.match(task)
    verified = (completed.group(3), "", completed.group(4)) if completed else None
    blockers = []
    for day, line in entries:
        done = DONE_EVENT_RE.match(line)
        if done and completed and done.group(2) == tid and done.group(3) == completed.group(4):
            candidate = (day, done.group(1), done.group(3))
            if candidate[:2] >= verified[:2]:
                verified = candidate
        match = LOG_ENTRY_RE.match(line)
        if not match or match["task"] != tid:
            continue
        if match["kind"] == "BLOCKER":
            blockers.append(f"{day} {match['message']}")
        elif match["kind"] in ("FINDING", "CONFIRMED", "REFUTED"):
            candidate = (day, line[2:7], match["message"])
            if verified is None or candidate[:2] >= verified[:2]:
                verified = candidate
    records.append(f"Last verified result: {verified[0]} {verified[2]}" if verified else "Last verified result: (none recorded)")
    print_preview("Task context", records, f"Run `task show {tid} --read-only` for details.")
    if blockers:
        print_preview("Recorded task blockers (check whether still active)", list(reversed(blockers)),
                      f"Run `task show {tid} --read-only` for the full history.")


def task_move(a, before, op, dn):
    """Reprioritize: move an open task to the top of ## Open or just before another open task."""
    if bool(a.top) == bool(a.before):
        sys.exit("task move ID needs exactly one of --top or --before OTHER_ID")
    line = find_task(a.text, op + dn)
    if line not in op:
        sys.exit(f"open task {a.text} not found")
    reordered = op.copy()
    reordered.remove(line)
    if a.top:
        at = next((i for i, l in enumerate(reordered) if TASK_RE.match(l)), 0)
    else:
        destination = find_task(a.before, op + dn)
        if destination not in reordered:
            sys.exit(f"open task {a.before} not found")
        at = reordered.index(destination)
    reordered.insert(at, line)
    reply = "\n".join(l for l in reordered if TASK_RE.match(l))
    if reordered == op:
        print(reply)
        return
    event = f"- {now()} task moved {a.text} " + ("to top" if a.top else f"before {a.before}")
    write_change(a, "TASKS.md", before, task_text(reordered, dn), event, reply)


def cmd_task(a):
    need_kb(suggest_init=not a.read_only)
    if not a.read_only:
        heal_tasks()
    before = read(ROOT / "TASKS.md")
    op, dn = read_tasks(before)
    if a.read_only:
        warn_task_repairs(op, dn)
    if a.action == "list":
        print("\n".join(l for l in op + (dn if a.all else []) if TASK_RE.match(l)) or "(no tasks)")
        return
    if a.action == "add":
        title = one_line(a.text)
        if not title:
            sys.exit("task add needs a title")
        guard(title)
        if a.parent:
            find_task(a.parent, op + dn)
        key = uuid.uuid5(uuid.NAMESPACE_URL, "dev-kit:task:" + a.request_id) if a.request_id else uuid.uuid4()
        tid = f"T-{key.hex[:16]}"
        if any(tid_of(line) == tid for line in op + dn):
            _, original_title, _, original_parent = task_key(find_task(tid, op + dn))
            if a.request_id and original_title == title and original_parent == a.parent:
                print(tid)
                return
            sys.exit(f"task ID {tid} already exists with a different record")
        same = [k[0] for k in map(task_key, op) if k and k[1].lower() == title.lower()]
        if same:
            print(f"Already open with this title: {', '.join(same)}. If {tid} is the same work, drop it.", file=sys.stderr)
        meta = f" · added {TODAY}" + (f" · from {a.parent}" if a.parent else "")
        op.append(f"- [ ] {tid} {title}{meta}")
        write_change(a, "TASKS.md", before, task_text(op, dn), f"- {now()} task added {tid}: {title}", tid)
        return
    if a.action == "show":
        return task_show(a.text, op, dn)
    if a.action == "move":
        return task_move(a, before, op, dn)
    tid = a.text
    current = find_task(tid, op + dn)
    evidence = one_line(a.evidence)
    if a.action == "done" and not evidence:
        sys.exit("--evidence is required (test run, command output, observed behaviour)")
    guard(evidence)
    if current not in op:
        if a.action in ("done", "drop"):
            closed = (DONE_RE if a.action == "done" else DROP_RE).match(current)
            if closed and closed.group(4) == (evidence or "n/a"):
                print(current)
                return
        sys.exit(f"task {tid} is already closed; review its recorded outcome")
    i = op.index(current)
    body = current[len("- [ ] "):]
    if a.action == "start":
        if current.startswith("- [~] "):
            print(f"{tid} is already in progress")
            return
        op[i] = f"- [~] {body} · started {TODAY}"
        write_change(a, "TASKS.md", before, task_text(op, dn), f"- {now()} task started {tid}", op[i])
        return
    op.pop(i)
    if a.action == "done":
        new = f"- [x] {body} · done {TODAY} · evidence: {evidence}"
        event = f"- {now()} task done {tid}; evidence: {evidence}"
    else:
        reason = evidence or "n/a"
        new = f"- [x] ~~{body}~~ · dropped {TODAY} · reason: {reason}"
        event = f"- {now()} task dropped {tid}; reason: {reason}"
    dn.insert(0, new)  # newest first; done items are history and are never removed
    write_change(a, "TASKS.md", before, task_text(op, dn), event, new)


# ---------------------------------------------------------------- knowledge

ENTRY_META_RE = re.compile(r" _\(\d{4}-\d{2}-\d{2}(?:; .*)?\)_$")


def cmd_note(a):
    need_kb()
    a.text, a.source = one_line(a.text), one_line(a.source)
    guard(a.text, a.source, a.section)
    key = slug(a.topic)
    p = ROOT / "knowledge" / f"{key}.md"
    if not p.exists():
        others = ", ".join(sorted(x.stem for x in (ROOT / "knowledge").glob("*.md")))
        print(f"note: new topic '{key}' (existing: {others}). Prefer an existing topic + --section if one fits.")
    write_if_missing(p, topic_template(key))
    section = a.section
    entry = f"- {a.text} _({TODAY}{'; ' + a.source if a.source else ''})_"
    lines = read(p).rstrip("\n").split("\n")
    if a.replace:
        i = find_entry(p, lines, a.replace)
        old = lines[i]
        lines[i] = entry
        save(p, "\n".join(lines) + "\n")
        append_session(f"- {now()} knowledge/{key}.md corrected: was \"{old[2:]}\"; now \"{a.text}\"")
        print(f"replaced in knowledge/{key}.md:\n  - was: {old[2:]}\n  + now: {entry[2:]}")
        return
    same = [l.strip()[2:] for l in lines if l.lstrip().startswith("- ")
            and one_line(ENTRY_META_RE.sub("", l.strip()[2:])).lower() == a.text.lower()]
    if same:
        print(f"already in knowledge/{key}.md, nothing added: {same[0]}\nUse --replace to update its date or source.")
        return
    if a.section:
        heads = [i for i, l in enumerate(lines) if l.startswith("## ")]
        want = a.section.lower().strip()
        match = [i for i in heads if lines[i][3:].strip().lower() == want] or \
                [i for i in heads if lines[i][3:].strip().lower().startswith(want)]
        if len(match) > 1:
            sys.exit(f"--section '{a.section}' is ambiguous in {key}.md: "
                     + " | ".join(lines[i][3:].strip() for i in match))
        if not match:
            lines += ["", f"## {a.section}", ""]
            at = len(lines)
        else:
            section = lines[match[0]][3:].strip()
            nxt = [h for h in heads if h > match[0]]
            at = nxt[0] if nxt else len(lines)
            while at > match[0] + 1 and lines[at - 1] == "":
                at -= 1
            if at == match[0] + 1:  # empty section: keep a blank line under the heading
                lines.insert(at, "")
                at += 1
        lines.insert(at, entry)
        if at + 1 < len(lines) and lines[at + 1].startswith("## "):
            lines.insert(at + 1, "")
    else:
        if lines[-1].strip() and not lines[-1].lstrip().startswith("- "):
            lines.append("")  # a list glued to a paragraph renders as part of it
        lines.append(entry)
    save(p, "\n".join(lines) + "\n")
    where = f"knowledge/{key}.md" + (f" § {section}" if section else "")
    append_session(f"- {now()} {where} += {a.text}")
    print(f"added to {where}")


def find_entry(p: Path, lines, match: str) -> int:
    """Index of the one bullet in a topic file containing `match` (case-insensitive); exits otherwise."""
    want = match.lower()
    hits = [i for i, l in enumerate(lines) if l.lstrip().startswith("- ") and want in l.lower()]
    if len(hits) != 1:
        found = "".join(f"\n  {lines[i].strip()[:150]}" for i in hits)
        sys.exit(f"'{match}' matches {len(hits)} entries in {p.name}; give text that matches exactly one."
                 + found)
    return hits[0]


def cmd_forget(a):
    """Delete a knowledge entry that is no longer true. The session log keeps what it said and why."""
    need_kb()
    a.reason = one_line(a.reason)
    guard(a.reason)
    key = slug(a.topic)
    p = ROOT / "knowledge" / f"{key}.md"
    if not p.exists():
        sys.exit(f"no topic {a.topic}")
    lines = read(p).rstrip("\n").split("\n")
    i = find_entry(p, lines, a.match)
    old = lines.pop(i)
    save(p, "\n".join(lines) + "\n")
    append_session(f"- {now()} knowledge/{key}.md removed \"{old.strip()[2:]}\"; reason: {a.reason}")
    print(f"removed from knowledge/{key}.md: {old.strip()[2:]}")


# ---------------------------------------------------------------- check (stale-fact detection)

# A path-like token: has a slash and a file-ish last segment (an extension or a dotfile), so prose
# such as "light/dark" or "input/output" is not mistaken for a path.
PATH_RE = re.compile(r"(?<![\w:/.-])((?:[\w.-]+/)+[\w.-]*\.[A-Za-z0-9]+)(?![\w/-])")
# Folders and files without an extension are harder to tell from prose. They must start in a folder the project
# has, and end in a slash, have three or more parts, or have a familiar name such as Dockerfile.
BARE_PATH_RE = re.compile(r"(?<![\w:/.@-])((?:[\w.-]+/)+[\w-]*)(?![\w/*{<$-]|\.\w)")
FAMILIAR_FILE_RE = re.compile(r"[A-Z]\w*file|LICENSE|CODEOWNERS")
RELATIVE_PREFIX_RE = re.compile(r"^(?:\.\.?/)+")
NPM_RE = re.compile(r"\bnpm run ([\w:.-]+)")
MAKE_RE = re.compile(r"(?:`|&& |\b[Rr]un(?:s|ning)? )make (\w(?:[\w./-]*\w)?)(?![\w=/-])")
NOT_TARGETS = set("a after again and as at before first for from if in it on once or so the then to twice when "
                  "which while with without".split())  # "run make before ..."


def bare_paths(text, folders):
    for path in BARE_PATH_RE.findall(text):
        parts = RELATIVE_PREFIX_RE.sub("", path).split("/")
        if (not parts[-1] or len(parts) > 2 or FAMILIAR_FILE_RE.fullmatch(parts[-1])) and parts[0] in folders:
            yield path


def path_exists(path, note):
    target = PROJECT / RELATIVE_PREFIX_RE.sub("", path)
    return (target.exists() or (note.parent / path).exists()               # Markdown links start at the note
            or (PROJECT / "node_modules" / path).exists()                  # package paths like expo/x.js
            or any(target.parent.glob(f"{target.name}.*")))                # src/lib/db for src/lib/db.ts


def make_targets():
    """Target names and patterns in the Makefile, or None if there is none or reading it can't list them all."""
    makefile = next((p for p in (PROJECT / n for n in ("GNUmakefile", "makefile", "Makefile")) if p.is_file()), None)
    if not makefile:
        return None
    text = makefile.read_text(encoding="utf-8", errors="replace").replace("\\\n", " ")
    rules = re.findall(r"^([^\s#:=][^#:=\n]*?)\s*::?(?!=)", text, re.M)
    if re.search(r"^(?:[-s]?include\b|\$\()", text, re.M) or any("$" in rule for rule in rules):
        return None
    return {name.replace("%", "*") for rule in rules for name in rule.split()}


def stale_refs():
    """-> [(file, line_no, reason, line)] for kit lines that point at paths, npm scripts or make targets that are gone."""
    targets = make_targets()
    folders = {p.name for p in PROJECT.iterdir() if p.is_dir()}  # by name: macOS would match "API/..." to api/
    scripts = None
    pkg = PROJECT / "package.json"
    if pkg.exists():
        try:
            scripts = set(json.loads(pkg.read_text(encoding="utf-8")).get("scripts", {}))
        except ValueError:
            pass
    out = []
    for p in sorted((ROOT / "knowledge").glob("*.md")):  # not STATUS/logs: they rightly name removed files
        for n, l in enumerate(read(p).splitlines(), 1):
            text = re.sub(r"\S+://\S+", "", l)
            missing = [m for m in [*PATH_RE.findall(text), *bare_paths(text, folders)] if not path_exists(m, p)]
            if missing:
                out.append((p, n, "missing path " + ", ".join(sorted(set(missing))), l))
            if scripts is not None:
                gone = [s for s in NPM_RE.findall(l) if s not in scripts]
                if gone:
                    out.append((p, n, "no npm script " + ", ".join(gone), l))
            if targets is not None and not re.search(r"\bcd ", l):  # another folder has its own Makefile
                gone = [t for t in MAKE_RE.findall(l) if t not in NOT_TARGETS and not (PROJECT / t).exists()
                        and not any(fnmatch.fnmatchcase(t, known) for known in targets)]
                if gone:
                    out.append((p, n, "no make target " + ", ".join(gone), l))
    return out


def cmd_check(a):
    need_kb()
    refs = stale_refs()
    for p, n, why, l in refs:
        print(f"{p.relative_to(ROOT).as_posix()}:{n}: {why}\n    {l.strip()[:160]}")
    if not refs:
        print("no stale references found")
        return
    print(f"{len(refs)} possibly stale line(s). Check each against the code, then fix it with "
          "`note TOPIC NEW_TEXT --replace OLD` or `forget TOPIC OLD --reason WHY`.")


def cmd_show(a):
    need_kb()
    p = ROOT / "knowledge" / f"{slug(a.topic)}.md"
    if not p.exists():
        sys.exit(f"no topic {a.topic}; topics: " + ", ".join(x.stem for x in (ROOT / 'knowledge').glob('*.md')))
    print(read(p))


def cmd_search(a):
    need_kb()
    phrase = one_line(a.term).lower()
    exact, loose = [], []
    for p in sorted(ROOT.rglob("*.md")):
        for n, line in enumerate(read(p).splitlines(), 1):
            line = EVENT_MARKER.sub("", line).strip()
            text = one_line(line).lower()
            if all(word in text for word in phrase.split()):
                (exact if phrase in text else loose).append(f"{p.relative_to(ROOT).as_posix()}:{n}: {line}")
    hits = exact + loose  # whole phrase first, so --limit cuts the loosest matches
    print("\n".join(hits[:a.limit]) or "(no matches)")
    if a.limit and len(hits) > a.limit:
        print("(more matches exist) Narrow the search or increase --limit.")


# ---------------------------------------------------------------- decisions

def cmd_decision(a):
    need_kb()
    d = ROOT / "decisions"
    if a.action == "new":
        a.title = one_line(a.title)
        guard(a.title)
        n = max((int(p.name[:4]) for p in numbered_decisions()), default=0) + 1
        p = d / f"{n:04d}-{slug(a.title)[:50]}.md"
        save(p, f"# {n:04d}. {a.title}\n\nDate: {TODAY}\nStatus: {a.status}\n\n"
                     "## Context\n\nTODO: what forced the decision.\n\n"
                     "## Decision\n\nTODO\n\n## Alternatives considered\n\nTODO\n\n"
                     "## Consequences\n\nTODO\n")
        append_session(f"- {now()} decision recorded {p.name}")
        print(p)
        return
    if not a.new:
        sys.exit("usage: decision supersede OLD NEW   (numbers or file names, e.g. decision supersede 1 2)")
    a.reason = one_line(a.reason)
    guard(a.reason)
    old, new = find_decision(a.title), find_decision(a.new)
    txt = re.sub(r"^Status:.*$", f"Status: superseded by {new.name} ({TODAY})",
                 read(old), count=1, flags=re.M)
    if a.reason:
        txt += f"\n## Superseded\n\n{a.reason}\n"
    save(old, txt)
    nt = read(new)
    head, heading, body = nt.partition("\n## ")
    link = re.search(r"^Supersedes:(.*)$", head, re.M)
    if not link:
        head = re.sub(r"^Status:.*$", lambda m: f"{m[0]}\nSupersedes: {old.name}", head, count=1, flags=re.M)
    elif old.name not in [name.strip() for name in link[1].split(",")]:
        head = f"{head[:link.end()].rstrip()}, {old.name}{head[link.end():]}"
    if head + heading + body != nt:
        save(new, head + heading + body)
    append_session(f"- {now()} decision {old.name} superseded by {new.name}: {a.reason or ''}")
    print(f"{old.name} -> superseded by {new.name}")


# ---------------------------------------------------------------- recap

def cmd_recap(a):
    """Markdown summary of a date range: for a PR description, a changelog or a weekly update."""
    need_kb()
    heal_tasks()
    since = a.since or TODAY
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
        sys.exit("--since takes a date: YYYY-MM-DD")
    op, dn = read_tasks()
    done = [(m.group(1), task_key(l)[1], m.group(3), m.group(4))
            for l in dn if (m := DONE_RE.match(l)) and m.group(3) >= since]
    dropped = [(m.group(1), task_key(l)[1], m.group(3), m.group(4))
               for l in dn if (m := DROP_RE.match(l)) and m.group(3) >= since]
    print(f"## Recap since {since}\n")
    if done:
        print("### Done\n")
        for tid, title, day, ev in reversed(done):  # oldest first reads as a story
            print(f"- **{title}** ({tid}, {day})\n  - Verified: {ev}")
        print()
    if dropped:
        print("### Dropped\n")
        for tid, title, day, why in reversed(dropped):
            print(f"- {title} ({tid}, {day}): {why}")
        print()
    decs = []
    for p in sorted((ROOT / "decisions").glob("*.md")):
        txt = read(p)
        d = re.search(r"^Date:\s*(\S+)", txt, re.M)
        if d and d.group(1) >= since:
            st = re.search(r"^Status:\s*(.+)$", txt, re.M)
            decs.append(f"- {txt.splitlines()[0].lstrip('# ')} [{st.group(1) if st else '?'}]")
    if decs:
        print("### Decisions\n\n" + "\n".join(decs) + "\n")
    facts = []
    for p in sorted((ROOT / "knowledge").glob("*.md")):
        for l in read(p).splitlines():
            d = re.search(r"_\((\d{4}-\d{2}-\d{2})", l)
            if l.startswith("- ") and d and d.group(1) >= since:
                facts.append(f"- {p.stem}: {re.sub(r' _[(].*[)]_$', '', l[2:])}")
    if facts and not a.no_knowledge:
        print("### Learned (knowledge added or corrected)\n\n" + "\n".join(facts) + "\n")
    still = [l for l in op if TASK_RE.match(l)]
    if still:
        print("### Still open\n\n" + "\n".join(still))
    if not (done or dropped or decs or facts or still):
        print("(nothing recorded in this range)")


# ---------------------------------------------------------------- git

def git(*args):
    """Output of a git command in the project, or None outside a repo / without git."""
    try:
        return subprocess.run(["git", "-C", str(PROJECT), *args], capture_output=True, check=True,
                              encoding="utf-8", errors="replace").stdout.strip()
    except Exception:
        return None


def git_state():
    """-> (branch, short_sha, n_uncommitted) or None."""
    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    if not branch:
        return None
    sha = git("rev-parse", "--short", "HEAD") or "no commits"
    dirty = git("status", "--porcelain")
    return branch, sha, len(dirty.splitlines()) if dirty else 0


# ---------------------------------------------------------------- handoff

def nest_headings(text):
    """STATUS.md is split on `## `, so a `## ` heading inside handoff text moves one level down."""
    return re.sub(r"^## ", "### ", text, flags=re.M)


def cmd_handoff(a):
    need_kb()
    guard(a.changed, a.in_progress, a.blockers, a.next)
    event_id = uuid.uuid5(uuid.NAMESPACE_URL, "dev-kit:handoff:" + a.request_id).hex if a.request_id else None
    reply = "STATUS.md rewritten; handoff appended to session log"
    if event_id:
        request = recorded_request(event_id)
        if request:
            if request != request_signature(a):
                sys.exit("handoff --request-id was already used for a different handoff")
            print("Handoff already recorded")
            return
    op, dn = read_tasks()
    if a.task:
        find_task(a.task, op + dn)
    ot = [line for line in op if TASK_RE.match(line)]
    g = git_state()
    gline = f"Git: branch {g[0]} @ {g[1]}, {g[2]} uncommitted file(s)\n\n" if g else ""
    task_meta = f"Task: {a.task}\n\n" if a.task else ""
    changed, progress, blockers, next_step = map(
        nest_headings, (a.changed, a.in_progress or "nothing", a.blockers or "none", a.next))
    timestamp = now()
    contents = (f"# Status (ephemeral — rewritten at each handoff)\n\nLast handoff: {TODAY} {timestamp}\n\n"
                f"{gline}{task_meta}## Changed this session\n\n{changed}\n\n"
                f"## In progress\n\n{progress}\n\n"
                f"## Blockers\n\n{blockers}\n\n## Next step\n\n{next_step}\n\n"
                f"## Open tasks at handoff ({len(ot)})\n\n" + ("\n".join(ot) or "none") + "\n")
    link = f" ({a.task})" if a.task else ""
    event = (f"\n### Handoff {timestamp}{link}\n- changed: {changed}\n- in progress: {progress}\n"
             f"- blockers: {blockers}\n- next{link}: {next_step}")
    status = ROOT / "STATUS.md"
    before = read(status) if status.exists() else None
    write_change(a, "STATUS.md", before, contents, event, reply, event_id=event_id)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("init", help="create the kit skeleton and topic files (idempotent)").set_defaults(f=cmd_init)
    s.add_parser("where", help="print the kit path").set_defaults(f=lambda a: print(ROOT))
    x = s.add_parser("load", help="status, open tasks, recent log, hypotheses, knowledge index")
    x.add_argument("--brief", action="store_true", help="bounded read-only summary for resuming work")
    x.add_argument("--task", help="with --brief, focus on this task ID")
    x.add_argument("--tail", type=int, default=25, metavar="N",
                   help="latest log lines (default: 25, capped at 10 with --brief, 0 omits the log)")
    x.set_defaults(f=cmd_load)
    x = s.add_parser("log", help="append a timestamped entry to today's session log")
    x.add_argument("text")
    x.add_argument("--kind", default="progress",
                   choices=["progress", "finding", "hypothesis", "confirmed", "refuted", "blocker"])
    x.add_argument("--resolves", help="confirmed/refuted: the hypothesis ID being settled")
    x.add_argument("--task", help="task ID this entry is about")
    x.set_defaults(f=cmd_log)
    x = s.add_parser("task", help="add | start | done | drop | list | show | move")
    x.add_argument("action", choices=["add", "start", "done", "drop", "list", "show", "move"])
    x.add_argument("text", nargs="?", help="task text (add) or id (start/done/drop/show/move)")
    x.add_argument("--top", action="store_true", help="move: to the top of the open list")
    x.add_argument("--before", help="move: just before this open task id")
    x.add_argument("--evidence", help="done: verification evidence; drop: reason")
    x.add_argument("--parent", help="add: id of the task this was discovered from")
    x.add_argument("--request-id", help="add: reuse this unique token to retry the same task creation")
    x.add_argument("--all", action="store_true", help="list: include done history")
    x.add_argument("--read-only", action="store_true", help="list/show: skip writing task merge repairs")
    x.set_defaults(f=cmd_task)
    x = s.add_parser("note", help="add a verified durable fact to knowledge/<topic>.md")
    x.add_argument("topic", help="architecture, design, security, production, setup, conventions, gotchas, or new")
    x.add_argument("text")
    x.add_argument("--section", help="heading to file it under (prefix match; created if missing)")
    x.add_argument("--source", help="how it was verified: test name, file:line, command")
    x.add_argument("--replace", metavar="OLD", help="replace the one entry containing OLD instead of appending")
    x.set_defaults(f=cmd_note)
    x = s.add_parser("forget", help="delete a knowledge entry that is no longer true (logged)")
    x.add_argument("topic")
    x.add_argument("match", help="text that occurs in exactly one entry of the topic")
    x.add_argument("--reason", required=True, help="why it no longer holds")
    x.set_defaults(f=cmd_forget)
    s.add_parser("check", help="flag knowledge lines that point at missing paths, npm scripts or make targets"
                 ).set_defaults(f=cmd_check)
    x = s.add_parser("recap", help="markdown summary since a date: done tasks + evidence, decisions, learnings")
    x.add_argument("--since", help="YYYY-MM-DD, inclusive (default: today)")
    x.add_argument("--no-knowledge", action="store_true", help="leave out the knowledge entries")
    x.set_defaults(f=cmd_recap)
    x = s.add_parser("show", help="print one knowledge topic")
    x.add_argument("topic")
    x.set_defaults(f=cmd_show)
    x = s.add_parser("search", help="find lines containing all the words, whole phrase first")
    x.add_argument("term")
    x.add_argument("--limit", type=int, metavar="N", help="print at most N matches")
    x.set_defaults(f=cmd_search)
    x = s.add_parser("decision", help="new TITLE | supersede OLD NEW")
    x.add_argument("action", choices=["new", "supersede"])
    x.add_argument("title", help="new: title; supersede: old number or file name")
    x.add_argument("new", nargs="?", help="supersede: new number or file name")
    x.add_argument("--status", default="accepted", choices=["accepted", "proposed"],
                   help="new: 'proposed' when the user still has to sign off")
    x.add_argument("--reason", help="supersede: why the approach changed")
    x.set_defaults(f=cmd_decision)
    x = s.add_parser("handoff", help="rewrite STATUS.md and log the handoff")
    x.add_argument("--changed", required=True)
    x.add_argument("--in-progress", dest="in_progress")
    x.add_argument("--blockers")
    x.add_argument("--task", help="task ID this handoff is about")
    x.add_argument("--request-id", help="reuse this unique token to retry the same handoff")
    x.add_argument("--next", required=True, help="the exact next step to resume")
    x.set_defaults(f=cmd_handoff)
    a = p.parse_args()
    if any(isinstance(value, str) and re.search("[\ud800-\udfff]", value) for value in vars(a).values()):
        p.error("arguments must be valid UTF-8 text")  # refused here, before a write that could never finish
    if a.cmd == "load" and a.tail < 0:
        p.error("--tail must be 0 or greater")
    if a.cmd == "load" and a.task and not a.brief:
        p.error("load --task requires --brief")
    if a.cmd == "search" and a.limit is not None and a.limit < 1:
        p.error("--limit must be at least 1")
    if a.cmd == "handoff" and a.request_id is not None and not a.request_id.strip():
        p.error("--request-id needs a nonempty token")
    if a.cmd == "task":
        if a.action != "list" and not a.text:
            p.error(f"task {a.action} needs text or id")
        if a.read_only and a.action not in ("list", "show"):
            p.error("--read-only applies to task list and task show")
        if a.request_id is not None and (a.action != "add" or not a.request_id.strip()):
            p.error("--request-id needs a nonempty token and applies to task add")
    with locked():
        pending = ROOT / PENDING_CHANGE
        if pending.exists():
            read_only = (a.cmd in ("where", "show", "search", "check") or (a.cmd == "load" and a.brief)
                         or (a.cmd == "task" and a.read_only))
            if read_only:
                print("A write was interrupted. Run `load` or retry the write to recover it.", file=sys.stderr)
            else:
                change = read_pending_change(pending)
                finish_change(change)
                if request_signature(a) == change["request"]:
                    print(change["reply"])
                    return
                print(f"Recovered an interrupted write to {change['target']}.", file=sys.stderr)
        a.f(a)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    main()
