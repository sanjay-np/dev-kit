#!/usr/bin/env python3
"""dev-kit: a project's development knowledge base and persistent todo list, on disk.

Layout (KB root: <repo-root>/docs/dev-kit, override with DEV_KIT_DIR):
  STATUS.md              ephemeral: what changed, in progress, blockers, exact next step
  TASKS.md               persistent todo list: ## Open / ## Done, ids T-001..., dated, with evidence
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
import hashlib
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: no locking, single-writer use only
    fcntl = None

KB_REL = Path("docs/dev-kit")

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
# `password: X` style: blocked only when X looks like a value, not a description or a reference.
KV_RE = re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|private[_-]?key|client[_-]?secret)"
                   r"\b\s*[:=]\s*['\"]?([^\s'\",;]+)")
URL_CRED_RE = re.compile(r"://[^/\s:@]+:([^/\s@]+)@([^/\s:]+)")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "host.docker.internal"}


def find_root() -> Path:
    env = os.environ.get("DEV_KIT_DIR")
    if env:
        return Path(env).resolve()
    cwd = Path.cwd().resolve()
    for d in [cwd, *cwd.parents]:  # an existing KB wins
        if (d / KB_REL / "TASKS.md").exists():
            return d / KB_REL
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True,
                             text=True, check=True).stdout.strip()
        return Path(top) / KB_REL
    except Exception:
        return cwd / KB_REL


ROOT = find_root()
TODAY = dt.date.today().isoformat()


def now() -> str:
    return dt.datetime.now().strftime("%H:%M")


def need_kb():
    if not (ROOT / "TASKS.md").exists():
        sys.exit(f"No dev-kit at {ROOT}. Run: devkit.py init")


def _is_value(v: str) -> bool:
    """True if v looks like an actual credential rather than prose or a pointer to one."""
    if len(v) < 6:
        return False
    if re.search(r"[.\[\](<>${}/]", v):                 # settings.X, os.environ[..], ${VAR}, <placeholder>, vault/path
        return False
    if re.fullmatch(r"[A-Z][A-Z0-9_]*", v):              # ENV_VAR_NAME
        return False
    if re.fullmatch(r"[A-Za-z][a-z]*(-[a-z]+)*", v):     # plain words: required, bcrypt-hashed, Bearer
        return False
    return True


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


def save(p: Path, text: str):
    """Atomic write: a crash mid-write never leaves a truncated file."""
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp")
    tmp.write_text(text)
    os.replace(tmp, p)


@contextlib.contextmanager
def locked():
    """Serialize all commands on this kit. The lock lives in the temp dir, not the repo."""
    key = hashlib.sha1(str(ROOT).encode()).hexdigest()[:12]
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
    with p.open("a") as f:
        f.write(line.rstrip() + "\n")


def topic_template(key: str) -> str:
    title, purpose, sections = TOPICS.get(key, (key.replace("-", " ").title(), "", []))
    out = f"# {title}\n\n" + (f"_{purpose}_\n\n" if purpose else "")
    return out + "".join(f"## {s}\n\n" for s in sections)


def bullets(text: str) -> int:
    return sum(1 for l in text.splitlines() if l.lstrip().startswith("- "))


# ---------------------------------------------------------------- init / load

def cmd_init(a):
    write_if_missing(ROOT / "STATUS.md", "# Status (ephemeral — rewritten at each handoff)\n\n"
                                         "_No handoff recorded yet._\n")
    write_if_missing(ROOT / "TASKS.md", "# Tasks\n\n## Open\n\n## Done\n\n")
    for key in TOPICS:
        write_if_missing(ROOT / "knowledge" / f"{key}.md", topic_template(key))
    # Two branches that both add tasks or log lines would otherwise conflict on every merge.
    # Union keeps both sides; read_tasks() then heals any duplicates the union leaves behind.
    write_if_missing(ROOT / ".gitattributes", "TASKS.md merge=union\nsessions/*.md merge=union\n")
    (ROOT / "sessions").mkdir(parents=True, exist_ok=True)
    (ROOT / "decisions").mkdir(parents=True, exist_ok=True)
    print(f"dev-kit ready at {ROOT}")


def cmd_load(a):
    """Everything a new session should read first (knowledge is indexed, not dumped)."""
    need_kb()
    heal_tasks()
    print(f"=== dev-kit: {ROOT}\n")
    status = (ROOT / "STATUS.md").read_text().split("\n## Open tasks at handoff")[0]  # live list follows
    print(status.strip(), "\n")
    m, g = re.search(r"^Git: branch (\S+) @ (\S+)", status, re.M), git_state()
    if m and g and m.group(1) != g[0]:
        print(f"!!! STATUS.md was written on branch {m.group(1)}, but you are on {g[0]}. "
              "Its next step may not apply here.\n")
    print("=== Open tasks")
    print("\n".join(open_tasks()) or "(none)", "\n")
    logs = sorted((ROOT / "sessions").glob("*.md"))
    if logs:
        lines = logs[-1].read_text().splitlines()
        print(f"=== Last session log: {logs[-1].name} (last {a.tail} lines)")
        print("\n".join(lines[-a.tail:]), "\n")
    hyp = unresolved_hypotheses()
    if hyp:
        print("=== Unresolved hypotheses (log --kind confirmed|refuted --resolves H-n)")
        print("\n".join(hyp), "\n")
    print("=== Knowledge (entries per topic; read the ones relevant to your task with `show <topic>`)")
    for p in sorted((ROOT / "knowledge").glob("*.md")):
        txt = p.read_text()
        n = bullets(txt)
        dates = re.findall(r"_\((\d{4}-\d{2}-\d{2})", txt)
        info = "<- empty" if n == 0 else f"latest entry {max(dates)}" if dates else ""
        print(f"  {p.stem:<14} {n:>3} entries   {info}")
    decs = sorted((ROOT / "decisions").glob("*.md"))
    if decs:
        print("\n=== Decisions")
        for p in decs:
            txt = p.read_text()
            m = re.search(r"^Status:\s*(.+)$", txt, re.M)
            todo = "  <- unfinished: still has TODO" if re.search(r"^TODO", txt, re.M) else ""
            print(f"  {p.name}  [{m.group(1) if m else '?'}]{todo}")
    stale = stale_refs()
    if stale:
        print(f"\n=== {len(stale)} knowledge line(s) point at missing paths or npm scripts: run `check`")


# ---------------------------------------------------------------- session log

HYP_RE = re.compile(r"\[HYPOTHESIS (H-\d+)\]")
RES_RE = re.compile(r"\[(?:CONFIRMED|REFUTED) (H-\d+)\]")


def all_log_lines():
    return [l for p in sorted((ROOT / "sessions").glob("*.md")) for l in p.read_text().splitlines()]


def unresolved_hypotheses():
    lines = all_log_lines()
    done = {m.group(1) for l in lines if (m := RES_RE.search(l))}
    return [l.strip() for l in lines if (m := HYP_RE.search(l)) and m.group(1) not in done]


def cmd_log(a):
    need_kb()
    a.text = one_line(a.text)
    guard(a.text)
    if a.resolves and a.kind not in ("confirmed", "refuted"):
        sys.exit("--resolves only goes with --kind confirmed or --kind refuted")
    if a.kind == "hypothesis":
        n = max((int(m.group(1)[2:]) for l in all_log_lines() if (m := HYP_RE.search(l))), default=0)
        tag = f"[HYPOTHESIS H-{n + 1}] "
    elif a.kind in ("confirmed", "refuted"):
        if a.resolves:
            lines = all_log_lines()
            if not any((m := HYP_RE.search(l)) and m.group(1) == a.resolves for l in lines):
                sys.exit(f"no hypothesis {a.resolves}; open ones: "
                         + (", ".join(HYP_RE.search(l).group(1) for l in unresolved_hypotheses()) or "none"))
            if any((m := RES_RE.search(l)) and m.group(1) == a.resolves for l in lines):
                sys.exit(f"{a.resolves} is already resolved")
        tag = f"[{a.kind.upper()}{' ' + a.resolves if a.resolves else ''}] "
    else:
        tag = {"progress": "", "finding": "[FINDING] ", "blocker": "[BLOCKER] "}[a.kind]
    if a.task:
        if not any(tid_of(l) == a.task for l in sum(read_tasks(), [])):
            sys.exit(f"--task {a.task}: no such task")
        tag += f"({a.task}) "
    append_session(f"- {now()} {tag}{a.text}")
    print(f"logged to sessions/{TODAY}.md: {tag.strip() or 'progress'}")


# ---------------------------------------------------------------- tasks

TASK_RE = re.compile(r"^- \[([ ~x])\] (?:~~)?(T-\d{3,})\b")


def read_tasks():
    """-> (open_lines, done_lines). Non-task lines inside a section are kept in place."""
    op, dn, cur = [], [], None
    for l in (ROOT / "TASKS.md").read_text().splitlines():
        if l.strip() == "## Open":
            cur = op
        elif l.strip() == "## Done":
            cur = dn
        elif cur is not None and l.strip():
            cur.append(l)
    return op, dn


def write_tasks(op, dn):
    save(ROOT / "TASKS.md", "# Tasks\n\n## Open\n\n" + "".join(l + "\n" for l in op) +
         "\n## Done\n\n" + "".join(l + "\n" for l in dn))


def tid_of(line):
    m = TASK_RE.match(line)
    return m.group(2) if m else None


def task_key(line):
    """(id, title) identifies one task across its states; the title stops at the first ' · ' metadata."""
    m = TASK_RE.match(line)
    if not m:
        return None
    return m.group(2), line[m.end():].strip().strip("~").split(" · ")[0].strip()


def heal_tasks():
    """Repair what a git union-merge of two branches can leave behind:
    the same task (id + title) open on one side and done on the other -> done wins;
    the same task in two states ([ ] vs [~], or done twice) -> keep the most advanced one;
    two different tasks sharing an id -> renumber the later one."""
    op, dn = read_tasks()
    msgs = []
    dn2, done_keys = [], set()
    for l in dn:  # newest first, so the first copy of a task is the one kept
        k = task_key(l)
        if k and k in done_keys:
            msgs.append(f"{k[0]} was in Done twice; kept the newest entry")
            continue
        if k:
            done_keys.add(k)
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
    used, nxt = set(), max((int(t[2:]) for l in op2 + dn2 if (t := tid_of(l))), default=0)
    for lst in (dn2, op2):
        for i, l in enumerate(lst):
            t = tid_of(l)
            if t and t in used:
                nxt += 1
                new = f"T-{nxt:03d}"
                lst[i] = l.replace(t, new, 1)
                msgs.append(f"duplicate id {t} renumbered to {new}: {l[6:60]}")
                t = new
            used.add(t)
    if msgs:
        write_tasks(op2, dn2)
        for m in msgs:
            append_session(f"- {now()} tasks healed: {m}")
            print(f"healed TASKS.md: {m}")


def open_tasks():
    return [l for l in read_tasks()[0] if TASK_RE.match(l)]


def task_history(tid):
    """-> ['YYYY-MM-DD HH:MM text'] for every session-log line that mentions tid."""
    rx = re.compile(rf"\b{re.escape(tid)}\b")
    out = []
    for p in sorted((ROOT / "sessions").glob("*.md")):
        for l in p.read_text().splitlines():
            if rx.search(l):
                out.append(f"{p.stem} {l.strip().lstrip('- ').strip()}")
    return out


def task_show(tid, op, dn):
    line = next((l for l in op + dn if tid_of(l) == tid), None)
    if not line:
        sys.exit(f"no task {tid}")
    print(line)
    kids = [l for l in op + dn if f" · from {tid}" in l]
    if kids:
        print("\nFollow-up tasks:\n" + "\n".join(kids))
    hist = task_history(tid)
    print("\nLog:\n" + ("\n".join(f"  {h}" for h in hist) if hist else "  (no log entries)"))


def task_move(a, op, dn):
    """Reprioritize: move an open task to the top of ## Open or just before another open task."""
    if bool(a.top) == bool(a.before):
        sys.exit("task move ID needs exactly one of --top or --before OTHER_ID")
    src = [i for i, l in enumerate(op) if tid_of(l) == a.text]
    if not src:
        sys.exit(f"open task {a.text} not found")
    line = op.pop(src[0])
    if a.top:
        at = next((i for i, l in enumerate(op) if TASK_RE.match(l)), 0)
    else:
        dst = [i for i, l in enumerate(op) if tid_of(l) == a.before]
        if not dst:
            sys.exit(f"open task {a.before} not found")
        at = dst[0]
    op.insert(at, line)
    write_tasks(op, dn)
    append_session(f"- {now()} task moved {a.text} " + ("to top" if a.top else f"before {a.before}"))
    print("\n".join(l for l in op if TASK_RE.match(l)))


def cmd_task(a):
    need_kb()
    heal_tasks()
    a.text, a.evidence = one_line(a.text), one_line(a.evidence)
    op, dn = read_tasks()
    if a.action == "list":
        print("\n".join(l for l in op + (dn if a.all else []) if TASK_RE.match(l)) or "(no tasks)")
        return
    if a.action == "add":
        guard(a.text)
        if a.parent and not any(tid_of(l) == a.parent for l in op + dn):
            sys.exit(f"--parent {a.parent}: no such task")
        ids = [int(m.group(2)[2:]) for l in op + dn if (m := TASK_RE.match(l))]
        tid = f"T-{(max(ids, default=0) + 1):03d}"
        meta = f" · added {TODAY}" + (f" · from {a.parent}" if a.parent else "")
        op.append(f"- [ ] {tid} {a.text}{meta}")
        write_tasks(op, dn)
        append_session(f"- {now()} task added {tid}: {a.text}")
        print(tid)
        return
    if a.action == "show":
        return task_show(a.text, op, dn)
    if a.action == "move":
        return task_move(a, op, dn)
    tid = a.text  # start / done / drop take an id
    hit = [i for i, l in enumerate(op) if (m := TASK_RE.match(l)) and m.group(2) == tid]
    if not hit:
        sys.exit(f"open task {tid} not found")
    i = hit[0]
    body = op[i][len("- [ ] "):]
    if a.action == "start":
        if op[i].startswith("- [~] "):
            print(f"{tid} is already in progress")
            return
        op[i] = f"- [~] {body} · started {TODAY}"
        write_tasks(op, dn)
        append_session(f"- {now()} task started {tid}")
        print(op[i])
        return
    guard(a.evidence)
    op.pop(i)
    if a.action == "done":
        if not a.evidence:
            sys.exit("--evidence is required (test run, command output, observed behaviour)")
        new = f"- [x] {body} · done {TODAY} · evidence: {a.evidence}"
        append_session(f"- {now()} task done {tid}; evidence: {a.evidence}")
    else:
        new = f"- [x] ~~{body}~~ · dropped {TODAY} · reason: {a.evidence or 'n/a'}"
        append_session(f"- {now()} task dropped {tid}; reason: {a.evidence or 'n/a'}")
    dn.insert(0, new)  # newest first; done items are history and are never removed
    write_tasks(op, dn)
    print(new)


# ---------------------------------------------------------------- knowledge

def cmd_note(a):
    need_kb()
    a.text, a.source = one_line(a.text), one_line(a.source)
    guard(a.text, a.source)
    key = slug(a.topic)
    p = ROOT / "knowledge" / f"{key}.md"
    if not p.exists():
        others = ", ".join(sorted(x.stem for x in (ROOT / "knowledge").glob("*.md")))
        print(f"note: new topic '{key}' (existing: {others}). Prefer an existing topic + --section if one fits.")
    write_if_missing(p, topic_template(key))
    section = a.section
    entry = f"- {a.text} _({TODAY}{'; ' + a.source if a.source else ''})_"
    lines = p.read_text().rstrip("\n").split("\n")
    if a.replace:
        i = find_entry(p, lines, a.replace)
        old = lines[i]
        lines[i] = entry
        save(p, "\n".join(lines) + "\n")
        append_session(f"- {now()} knowledge/{key}.md corrected: was \"{old[2:]}\"; now \"{a.text}\"")
        print(f"replaced in knowledge/{key}.md:\n  - was: {old[2:]}\n  + now: {entry[2:]}")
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
    lines = p.read_text().rstrip("\n").split("\n")
    i = find_entry(p, lines, a.match)
    old = lines.pop(i)
    save(p, "\n".join(lines) + "\n")
    append_session(f"- {now()} knowledge/{key}.md removed \"{old.strip()[2:]}\"; reason: {a.reason}")
    print(f"removed from knowledge/{key}.md: {old.strip()[2:]}")


# ---------------------------------------------------------------- check (stale-fact detection)

PROJECT = ROOT.parent.parent if ROOT.parts[-2:] == KB_REL.parts else Path.cwd()
# A path-like token: has a slash and a file-ish last segment (an extension or a dotfile), so prose
# such as "light/dark" or "input/output" is not mistaken for a path.
PATH_RE = re.compile(r"(?<![\w:/.-])((?:[\w.-]+/)+[\w.-]*\.[A-Za-z0-9]+)(?![\w/-])")
NPM_RE = re.compile(r"\bnpm run ([\w:.-]+)")


def stale_refs():
    """-> [(file, line_no, reason, line)] for kit lines that point at paths or npm scripts that are gone."""
    scripts = None
    pkg = PROJECT / "package.json"
    if pkg.exists():
        try:
            import json
            scripts = set(json.loads(pkg.read_text()).get("scripts", {}))
        except ValueError:
            pass
    out = []
    for p in sorted((ROOT / "knowledge").glob("*.md")):  # not STATUS/logs: they rightly name removed files
        for n, l in enumerate(p.read_text().splitlines(), 1):
            missing = [m for m in PATH_RE.findall(re.sub(r"\S+://\S+", "", l))
                       if "*" not in m and not (PROJECT / m.lstrip("./")).exists()
                       and not (PROJECT / "node_modules" / m).exists()]  # package paths like expo/x.js
            if missing:
                out.append((p, n, "missing path " + ", ".join(sorted(set(missing))), l))
            if scripts is not None:
                gone = [s for s in NPM_RE.findall(l) if s not in scripts]
                if gone:
                    out.append((p, n, "no npm script " + ", ".join(gone), l))
    return out


def cmd_check(a):
    need_kb()
    refs = stale_refs()
    for p, n, why, l in refs:
        print(f"{p.relative_to(ROOT)}:{n}: {why}\n    {l.strip()[:160]}")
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
    print(p.read_text())


def cmd_search(a):
    need_kb()
    rx = re.compile(re.escape(a.term), re.I)
    hits = 0
    for p in sorted(ROOT.rglob("*.md")):
        for n, l in enumerate(p.read_text().splitlines(), 1):
            if rx.search(l):
                print(f"{p.relative_to(ROOT)}:{n}: {l.strip()}")
                hits += 1
    if not hits:
        print("(no matches)")


# ---------------------------------------------------------------- decisions

def cmd_decision(a):
    need_kb()
    d = ROOT / "decisions"
    if a.action == "new":
        a.title = one_line(a.title)
        guard(a.title)
        n = max((int(p.name[:4]) for p in d.glob("[0-9][0-9][0-9][0-9]-*.md")), default=0) + 1
        p = d / f"{n:04d}-{slug(a.title)[:50]}.md"
        save(p, f"# {n:04d}. {a.title}\n\nDate: {TODAY}\nStatus: {a.status}\n\n"
                     "## Context\n\nTODO: what forced the decision.\n\n"
                     "## Decision\n\nTODO\n\n## Alternatives considered\n\nTODO\n\n"
                     "## Consequences\n\nTODO\n")
        append_session(f"- {now()} decision recorded {p.name}")
        print(p)
        return
    if not (a.title.isdigit() and a.new and a.new.isdigit()):
        sys.exit("usage: decision supersede OLD_NUMBER NEW_NUMBER   (e.g. decision supersede 1 2)")
    old = next(d.glob(f"{int(a.title):04d}-*.md"), None)
    new = next(d.glob(f"{int(a.new):04d}-*.md"), None)
    if not old or not new:
        sys.exit("both decision numbers must exist; see: devkit.py load")
    a.reason = one_line(a.reason)
    txt = re.sub(r"^Status:.*$", f"Status: superseded by {new.name} ({TODAY})",
                 old.read_text(), count=1, flags=re.M)
    if a.reason:
        txt += f"\n## Superseded\n\n{a.reason}\n"
    save(old, txt)
    nt = new.read_text()
    if "Supersedes:" not in nt:
        save(new, re.sub(r"^(Status:.*)$", rf"\1\nSupersedes: {old.name}", nt, count=1, flags=re.M))
    append_session(f"- {now()} decision {old.name} superseded by {new.name}: {a.reason or ''}")
    print(f"{old.name} -> superseded by {new.name}")


# ---------------------------------------------------------------- recap

DONE_RE = re.compile(r"^- \[x\] (T-\d+) (.*?) · .*?· done (\d{4}-\d{2}-\d{2}) · evidence: (.*)$")
DROP_RE = re.compile(r"^- \[x\] ~~(T-\d+) (.*?) · .*?~~ · dropped (\d{4}-\d{2}-\d{2}) · reason: (.*)$")


def cmd_recap(a):
    """Markdown summary of a date range: for a PR description, a changelog or a weekly update."""
    need_kb()
    heal_tasks()
    since = a.since or TODAY
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", since):
        sys.exit("--since takes a date: YYYY-MM-DD")
    op, dn = read_tasks()
    done = [m.groups() for l in dn if (m := DONE_RE.match(l)) and m.group(3) >= since]
    dropped = [m.groups() for l in dn if (m := DROP_RE.match(l)) and m.group(3) >= since]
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
        txt = p.read_text()
        d = re.search(r"^Date:\s*(\S+)", txt, re.M)
        if d and d.group(1) >= since:
            st = re.search(r"^Status:\s*(.+)$", txt, re.M)
            decs.append(f"- {txt.splitlines()[0].lstrip('# ')} [{st.group(1) if st else '?'}]")
    if decs:
        print("### Decisions\n\n" + "\n".join(decs) + "\n")
    facts = []
    for p in sorted((ROOT / "knowledge").glob("*.md")):
        for l in p.read_text().splitlines():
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
        return subprocess.run(["git", "-C", str(PROJECT), *args], capture_output=True, text=True,
                              check=True).stdout.strip()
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

def cmd_handoff(a):
    need_kb()
    guard(a.changed, a.in_progress, a.blockers, a.next)
    ot = open_tasks()
    g = git_state()
    gline = f"Git: branch {g[0]} @ {g[1]}, {g[2]} uncommitted file(s)\n\n" if g else ""
    save(ROOT / "STATUS.md",
        f"# Status (ephemeral — rewritten at each handoff)\n\nLast handoff: {TODAY} {now()}\n\n{gline}"
        f"## Changed this session\n\n{a.changed}\n\n## In progress\n\n{a.in_progress or 'nothing'}\n\n"
        f"## Blockers\n\n{a.blockers or 'none'}\n\n## Next step\n\n{a.next}\n\n"
        f"## Open tasks at handoff ({len(ot)})\n\n" + ("\n".join(ot) or "none") + "\n")
    append_session(f"\n### Handoff {now()}\n- changed: {a.changed}\n- in progress: "
                   f"{a.in_progress or 'nothing'}\n- blockers: {a.blockers or 'none'}\n- next: {a.next}\n")
    print("STATUS.md rewritten; handoff appended to session log")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("init", help="create the kit skeleton and topic files (idempotent)").set_defaults(f=cmd_init)
    s.add_parser("where", help="print the kit path").set_defaults(f=lambda a: print(ROOT))
    x = s.add_parser("load", help="status, open tasks, recent log, hypotheses, knowledge index")
    x.add_argument("--tail", type=int, default=25)
    x.set_defaults(f=cmd_load)
    x = s.add_parser("log", help="append a timestamped entry to today's session log")
    x.add_argument("text")
    x.add_argument("--kind", default="progress",
                   choices=["progress", "finding", "hypothesis", "confirmed", "refuted", "blocker"])
    x.add_argument("--resolves", help="confirmed/refuted: the H-n id being settled")
    x.add_argument("--task", help="T-nnn this entry is about; `task show` collects them")
    x.set_defaults(f=cmd_log)
    x = s.add_parser("task", help="add | start | done | drop | list | show | move")
    x.add_argument("action", choices=["add", "start", "done", "drop", "list", "show", "move"])
    x.add_argument("text", nargs="?", help="task text (add) or id (start/done/drop/show/move)")
    x.add_argument("--top", action="store_true", help="move: to the top of the open list")
    x.add_argument("--before", help="move: just before this open task id")
    x.add_argument("--evidence", help="done: verification evidence; drop: reason")
    x.add_argument("--parent", help="add: id of the task this was discovered from")
    x.add_argument("--all", action="store_true", help="list: include done history")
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
    s.add_parser("check", help="flag knowledge lines that point at missing paths or npm scripts"
                 ).set_defaults(f=cmd_check)
    x = s.add_parser("recap", help="markdown summary since a date: done tasks + evidence, decisions, learnings")
    x.add_argument("--since", help="YYYY-MM-DD, inclusive (default: today)")
    x.add_argument("--no-knowledge", action="store_true", help="leave out the knowledge entries")
    x.set_defaults(f=cmd_recap)
    x = s.add_parser("show", help="print one knowledge topic")
    x.add_argument("topic")
    x.set_defaults(f=cmd_show)
    x = s.add_parser("search", help="case-insensitive search across the whole kit")
    x.add_argument("term")
    x.set_defaults(f=cmd_search)
    x = s.add_parser("decision", help="new TITLE | supersede OLD_NUM NEW_NUM")
    x.add_argument("action", choices=["new", "supersede"])
    x.add_argument("title", help="new: title; supersede: old number")
    x.add_argument("new", nargs="?", help="supersede: new number")
    x.add_argument("--status", default="accepted", choices=["accepted", "proposed"],
                   help="new: 'proposed' when the user still has to sign off")
    x.add_argument("--reason", help="supersede: why the approach changed")
    x.set_defaults(f=cmd_decision)
    x = s.add_parser("handoff", help="rewrite STATUS.md and log the handoff")
    x.add_argument("--changed", required=True)
    x.add_argument("--in-progress", dest="in_progress")
    x.add_argument("--blockers")
    x.add_argument("--next", required=True, help="the exact next step to resume")
    x.set_defaults(f=cmd_handoff)
    a = p.parse_args()
    if a.cmd == "task" and a.action != "list" and not a.text:
        p.error(f"task {a.action} needs text or id")
    with locked():
        a.f(a)


if __name__ == "__main__":
    main()
