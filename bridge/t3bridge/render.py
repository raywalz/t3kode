"""Turn T3 data into the small, plain-text shapes the device shows.

Pure functions only, so they're easy to test against recorded transcripts.
E-ink fonts may lack emoji, so output sticks to common symbols (▸ •).
"""

from __future__ import annotations

import base64
import html
import hashlib
import posixpath
import re
import shlex
import urllib.parse
from datetime import datetime

from . import prs
from .markdown import image_placeholder, text_html, to_html

LIVE_STATUSES = {"queued", "preparing", "starting", "running", "waiting"}

TOOL_MARK = "▸"
NOTE_MARK = "•"


def short_id(long_id: str) -> str:
    """Stable 8-character alias for an opaque T3 ID."""
    digest = hashlib.sha1(long_id.encode()).digest()
    return base64.b32encode(digest).decode()[:8].lower()


def thread_state(thread: dict) -> str:
    """needs_you | working | failed | done | idle"""
    if thread.get("pendingRuntimeRequest"):
        return "needs_you"
    status = thread.get("status")
    if status in LIVE_STATUSES:
        return "working"
    if status == "failed":
        return "failed"
    if status == "idle" and not thread.get("latestRunCompletedAt"):
        return "idle"
    return "done"


def pull_requests(thread: dict) -> list[dict]:
    """The thread's linked PRs, open ones first, each with a one-line status the way the
    app's PR row sums it up: "open · checks pass · needs review · conflicts"."""
    out = []
    project = short_id(thread["projectId"]) if thread.get("projectId") else None
    for pr in thread.get("pullRequests") or []:
        snap = pr.get("snapshot") or {}
        out.append({"number": pr.get("number"), "repo": pr.get("repository"), "url": pr.get("url"),
                    "host": pr.get("host"), "project": project,
                    "title": snap.get("title") or pr.get("repository") or "", "status": prs.status(snap),
                    "open": snap.get("state") == "open"})
    out.sort(key=lambda p: not p["open"])  # stable: T3's order within each
    return out


def format_tokens(n: float) -> str:
    """Token counts the way the app's context meter shows them: 950, 9.5k, 220k, 1m."""
    if n < 1_000:
        return str(round(n))
    if n < 10_000:
        return f"{n / 1_000:.1f}".removesuffix(".0") + "k"
    if n < 999_500:
        return f"{round(n / 1_000)}k"
    return f"{n / 1_000_000:.1f}".removesuffix(".0") + "m"


def context_usage(projection: dict) -> dict | None:
    """How full the agent's context window is, picked like the app's context meter: the
    newest token report from the thread's provider turns, else its provider thread's
    last report. {used, max, percent, label}; max and percent are None when the provider
    doesn't say how big the window is."""
    latest = None
    for turn in projection.get("providerTurns") or []:
        usage = turn.get("tokenUsage")
        if isinstance(usage, dict) and (latest is None or
                                        str(usage.get("updatedAt")) >= str(latest.get("updatedAt"))):
            latest = usage
    if latest is None:
        active = (projection.get("thread") or {}).get("activeProviderThreadId")
        latest = next((p.get("contextUsage") for p in projection.get("providerThreads") or []
                       if p.get("id") == active), None)
    used = latest.get("usedTokens") if isinstance(latest, dict) else None
    if not isinstance(used, (int, float)) or used < 0:
        return None
    max_ = latest.get("maxTokens")
    if not isinstance(max_, (int, float)) or max_ <= 0:
        return {"used": used, "max": None, "percent": None,
                "label": f"{format_tokens(used)} tokens of context used"}
    percent = min(100, round(used / max_ * 100))
    return {"used": used, "max": max_, "percent": percent,
            "label": f"{percent}% of context used ({format_tokens(used)} of {format_tokens(max_)})"}


_ACTIVE_RUN = {"preparing", "starting", "running", "waiting"}


def active_run(projection: dict) -> dict | None:
    return next((r for r in reversed(projection.get("runs") or []) if r.get("status") in _ACTIVE_RUN), None)


def last_run(projection: dict) -> dict | None:
    """The latest run that ran and wasn't undone, as T3's latestExecutedRun picks it: a
    queued message cancelled before it started never ran; the last to end is the latest."""
    ran = [r for r in projection.get("runs") or []
           if r.get("status") not in ("queued", "rolled_back")
           and not (r.get("status") == "cancelled" and not r.get("startedAt"))]

    def key(r: dict) -> tuple:
        ended = _ts(r.get("completedAt"))
        return ended is None, ended.timestamp() if ended else 0, r.get("ordinal", 0)
    return max(ran, key=key, default=None)


def queue_state(projection: dict) -> dict | None:
    """Messages waiting for the running turn to end, as the app's queue above the
    composer lists them (T3's deriveThreadQueueWorkflowState): oldest first, with what
    can be done with them. None when nothing is queued.
    {items: [{id, run, text}], held, can_send_now, can_steer}"""
    runs = projection.get("runs") or []
    messages = {m.get("id"): m for m in projection.get("messages") or [] if isinstance(m, dict)}
    automatic = {mid for mid, m in messages.items()
                 if m.get("delegatedCompletion") is not None or m.get("notification") is not None}
    queued = [r for r in runs if r.get("status") == "queued" and r.get("userMessageId") not in automatic]
    if not queued:
        return None
    queued.sort(key=lambda r: (r["queuePosition"] if r.get("queuePosition") is not None else r.get("ordinal", 0),
                               r.get("ordinal", 0)))
    active = active_run(projection)
    # The provider session the active run (else the thread) uses, for its steering support.
    pt_id = (active or {}).get("providerThreadId") or (projection.get("thread") or {}).get("activeProviderThreadId")
    pts = projection.get("providerThreads") or []
    pt = next((p for p in pts if p.get("id") == pt_id), None) or next(
        (p for p in pts if p.get("providerSessionId")), None)
    sessions = projection.get("providerSessions") or []
    sid = (pt or {}).get("providerSessionId")
    session = next((s for s in sessions if s.get("id") == sid), None) if sid else next(
        (s for s in reversed(sessions) if s.get("status") not in ("stopped", "error")), None)
    turns_caps = (((session or {}).get("capabilities") or {}).get("turns")) or {}
    steerable = bool(active and active.get("status") == "running" and active.get("activeAttemptId") and any(
        t.get("runAttemptId") == active["activeAttemptId"] and t.get("status") == "running"
        for t in projection.get("providerTurns") or []))
    thread = projection.get("thread") or {}
    items = []
    for r in queued:
        m = messages.get(r.get("userMessageId")) or {}
        text = ((m.get("context") or {}).get("guest") or {}).get("text") or m.get("text") or "Queued message"
        items.append({"id": short_id(r["id"]), "run": r["id"], "text": user_message(text.strip())[0]})
    return {
        "items": items,
        "held": any(r.get("queueHeld") is True for r in queued),
        "can_send_now": active is None and not thread.get("archivedAt") and not thread.get("deletedAt"),
        "can_steer": steerable and bool(turns_caps.get("supportsActiveSteering")
                                        or turns_caps.get("supportsSteeringByInterruptRestart")),
    }


def todo_list(items: list[dict], live_run: str | None) -> dict | None:
    """The agent's task list (its to-do tool or plan updates), as the app's
    "Tasks 3/7" banner picks it: the running turn's list, else the latest one. A finished
    turn's list shows only while steps are left undone."""
    lists = [it for it in items if it.get("type") == "todo_list" and it.get("steps")]
    if not lists:
        return None
    todo = next((it for it in reversed(lists) if live_run and it.get("runId") == live_run), lists[-1])
    steps = [{"text": str(s.get("text") or "").strip(), "status": s.get("status") or "pending"}
             for s in todo["steps"] if isinstance(s, dict)]
    steps = [s for s in steps if s["text"]]
    done = sum(s["status"] == "completed" for s in steps)
    live = bool(live_run) and todo.get("runId") == live_run
    if not steps or (not live and done == len(steps)):
        return None
    return {"done": done, "total": len(steps), "live": live, "steps": steps}


def is_unread(thread: dict) -> bool:
    finished = thread.get("latestRunCompletedAt")
    visited = thread.get("lastVisitedAt")
    return bool(finished) and (not visited or visited < finished)


# ---- text cleanup -----------------------------------------------------------

# Agents once ended replies with <!-- replies: ["…", …] --> for the bridge to offer;
# T3's own prompt suggestion replaced that, but older threads (and agents still told to)
# have them. T3's desktop hides HTML comments, so the bridge strips a trailing one too.
_REPLIES = re.compile(r"\s*<!--\s*(?:replies\s*:\s*)?\[.*?\]\s*-->\s*\Z", re.S | re.I)


def strip_replies(text: str) -> str:
    """The text without a trailing replies comment. One quoted mid-reply stays."""
    m = _REPLIES.search(text)
    return text[: m.start()] if m else text


_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_BOLD = re.compile(r"(\*\*|__)(.+?)\1")
_CODE = re.compile(r"`([^`\n]+)`")
_HEADING = re.compile(r"^#{1,6}\s+", re.M)
_BULLET = re.compile(r"^(\s*)[-*]\s+", re.M)
_FENCE = re.compile(r"^```.*$\n?", re.M)
_ITALIC = re.compile(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$\n?", re.M)


def clean_text(text: str) -> str:
    """Strip the markdown that reads badly as plain text."""
    text = _FENCE.sub("", text)
    text = _LINK.sub(lambda m: m.group(1) if m.group(1) != m.group(2) else m.group(2), text)
    text = _BOLD.sub(r"\2", text)
    text = _ITALIC.sub(r"\1", text)
    text = _TABLE_SEP.sub("", text)
    text = _CODE.sub(r"\1", text)
    text = _HEADING.sub("", text)
    text = _BULLET.sub(lambda m: f"{m.group(1)}{NOTE_MARK} ", text)
    return text.strip()


# ---- tool calls -------------------------------------------------------------

_SKIP_TOOLS = {"ToolSearch", "TodoWrite", "AskUserQuestion", "ExitPlanMode", "EnterPlanMode"}
_EDIT_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit", "apply_patch"}
_WRAPPERS = {"sudo", "timeout", "time", "nohup", "env", "exec", "xargs", "nice"}


def _base(path: str) -> str:
    return posixpath.basename(str(path).rstrip("/")) or str(path)


_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2\s*(?=\n|$)", re.S)
_PROGRAM = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.+-]*$")
_BUILTINS = {"cd", "set", "export", "echo", "true", "false", "printf", "test", "[", "[[",
             "source", ".", "unset", "local", "read", "exit", "return", "done", "fi",
             "for", "in", "esac", "case"}
_KEYWORDS = {"do", "then", "else", "elif", "if", "while", "until", "!"}
_SEPARATORS = {"&&", "||", ";", "&", "(", ")", "{", "}"}


def _tokens(command: str) -> list[str]:
    # Newlines separate commands. Inside quotes the swap only changes the quoted text.
    lex = shlex.shlex(command.replace("\n", ";"), posix=True, punctuation_chars=";&|(){}")
    lex.whitespace_split = True
    lex.commenters = "#"
    try:
        return list(lex)
    except ValueError:  # unbalanced quotes
        return command.split()


def command_programs(command: str) -> list[str]:
    """The programs a shell command starts, skipping builtins, env/sudo wrappers,
    pipe filters (`| head`), and heredoc bodies. ssh/scp keep their host."""
    command = _HEREDOC.sub("", command)
    out: list[str] = []
    start, after_pipe = True, False
    words: list[str] = []

    def take(words: list[str], piped: bool) -> None:
        while words and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]) or words[0] in _WRAPPERS
                         or words[0] in _KEYWORDS or re.match(r"^-|^\d+[smh]?$", words[0])):
            words.pop(0)
        if piped or not words or words[0] in _BUILTINS:
            return
        prog = _base(words[0])
        if not _PROGRAM.match(prog):
            return
        if prog in ("ssh", "scp") and len(words) > 1:
            host = next((w for w in words[1:] if not w.startswith("-")), "")
            host = host.split("@")[-1].split(":")[0]
            prog = f"{prog} {host}" if host and _PROGRAM.match(host) else prog
        if prog not in out:
            out.append(prog)

    for tok in _tokens(command):
        if tok in _SEPARATORS or tok == "|" or tok.startswith(("|", ";", "&")):
            if words:
                take(words, after_pipe)
            words = []
            after_pipe = tok in ("|", "|&")
            start = True
            continue
        if start:
            words.append(tok)
    if words:
        take(words, after_pipe)
    return out


def describe_tool(item: dict) -> tuple[str, list[str]] | None:
    """(verb, objects) for a tool-like item, or None to leave it out."""
    kind = item.get("type")
    if kind == "command_execution":
        if item.get("input") == "Preparing workspace":
            return None
        return "ran", command_programs(item.get("input", "")) or ["a command"]
    if kind == "file_change":
        return "edited", [_base(item.get("fileName", "a file"))]
    if kind == "web_search":
        return "searched", ["the web"]
    if kind == "file_search":
        return "searched", ["files"]
    if kind == "dynamic_tool":
        name = item.get("toolName") or "a tool"
        args = item.get("input") if isinstance(item.get("input"), dict) else {}
        if name in _SKIP_TOOLS:
            return None
        if name == "Read":
            return "read", [_base(args.get("file_path", "a file"))]
        if name in _EDIT_TOOLS:
            return "edited", [_base(args.get("file_path") or args.get("notebook_path") or "a file")]
        if name in ("Grep", "Glob"):
            return "searched", ["files"]
        if name == "WebSearch":
            return "searched", ["the web"]
        if name == "WebFetch":
            url = str(args.get("url", ""))
            return "fetched", [re.sub(r"^https?://([^/]+).*$", r"\1", url) or "a page"]
        if name == "Bash":
            return "ran", command_programs(str(args.get("command", ""))) or ["a command"]
        if name in ("Agent", "Task"):
            return "delegated", ["a task"]
        # mcp__server__tool and server.tool → tool
        short = re.split(r"__|\.", name)[-1]
        return "used", [short]
    return None


def summarize_tools(group: list[tuple[str, list[str], bool]], width: int = 90) -> str:
    """One line for a run of tool calls: '▸ ran ssh kobo, grep · edited a.py (1 failed)'."""
    by_verb: dict[str, list[str]] = {}
    failed = 0
    for verb, objs, ok in group:
        bucket = by_verb.setdefault(verb, [])
        for o in objs:
            if o not in bucket:
                bucket.append(o)
        failed += 0 if ok else 1
    parts = []
    for verb, objs in by_verb.items():
        shown = ", ".join(objs[:3])
        if len(objs) > 3:
            shown += f" +{len(objs) - 3}"
        parts.append(f"{verb} {shown}" if shown else verb)
    line = f"{TOOL_MARK} " + " · ".join(parts)
    if failed:
        line += f" ({failed} failed)"
    return line if len(line) <= width else line[: width - 1] + "…"


# ---- transcript -------------------------------------------------------------


def _note(item: dict) -> str | None:
    kind = item.get("type")
    if kind == "notification":
        return item.get("summary") or item.get("title")
    if kind == "system_notice":
        return item.get("message")
    if kind == "error":
        failure = item.get("failure") or {}
        return "Error: " + str(failure.get("message") or item.get("title") or "unknown")[:300]
    if kind == "run_interrupt_result":
        return "Stopped"
    if kind == "secret_request":
        label = item.get("label", "a secret")
        status = item.get("secretStatus")
        if status == "saved":
            return f"Secret saved: {label}"
        if status == "declined":
            return f"Declined to give a secret: {label}"
        if status == "pending" and (item.get("_visibility") or "local") != "local":
            return f"Asked for a secret ({label}). Answer it in the thread that asked."
        return f"Asked for a secret: {label}"
    if kind == "link_request":
        return "Asked to link an environment. Answer it on another device."
    if kind == "handoff":
        return f"Switched to {item.get('toModel') or 'another model'}"
    if kind == "approval_request":
        return f"Approval: {item.get('prompt') or item.get('reason') or item.get('requestKind')}"
    if kind == "user_input_request":
        lines = []
        answers = (item.get("questionAnswer") or {}).get("answers") or {}
        for q in item.get("questions", []):
            a = answers.get(q.get("id"))
            if isinstance(a, list):
                a = ", ".join(map(str, a))
            lines.append(f"Q: {q.get('question')}" + (f" → {a}" if a else ""))
        return "\n".join(lines) or None
    return None


_TOOL_KINDS = {"command_execution", "file_change", "web_search", "file_search", "dynamic_tool"}
# Subagents get their own line (and a link to their thread), not a tool-run summary.
_FOLDABLE_AFTER_REPLY = _TOOL_KINDS | {"subagent"}
_SUBAGENT_DONE = {"completed", "failed", "cancelled", "interrupted"}
_SILENT = {"reasoning", "checkpoint", "todo_list", "compaction", "thread_created", "fork",
           "run_interrupt_request"}


# ---- turn folding -----------------------------------------------------------
# Like T3's web timeline (MessagesTimeline.logic.ts): while a run is live every step
# shows; once it ends, everything between your message and the agent's final reply
# folds into one "Worked for 1m 12s" row that can be expanded.

_FOLD = "__fold__"
# What the app sends when you tap Implement on a proposed plan (apps/web/src/proposedPlan.ts).
PLAN_PROMPT = "PLEASE IMPLEMENT THIS PLAN:\n"

# A quote you cited in T3 (select text in a reply, add a comment): a markdown link whose
# address carries the quoted text and your comment, URL-encoded.
_CITATION = re.compile(r"\[[^\]\n]*\]\((t3-citation://[^)\s]+)\)")
QUOTE_MAX = 300


def user_message(text: str) -> tuple[str, str]:
    """Your message as (plain text, HTML), with each citation shown as its quoted text
    (clipped) in a block quote, then your comment on it."""
    plain: list[str] = []
    out: list[str] = []
    pos = 0

    def add(t: str) -> None:
        t = t.strip()
        if t:
            plain.append(t)
            out.append(text_html(t))

    for m in _CITATION.finditer(text):
        add(text[pos:m.start()])
        pos = m.end()
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(m.group(1)).query)
        quote = re.sub(r"\n\s*\n(\s*\n)+", "\n\n", (q.get("text") or [""])[0].strip())
        if len(quote) > QUOTE_MAX:
            quote = quote[:QUOTE_MAX - 1].rstrip() + "…"
        if quote:
            plain.append(f"“{quote}”")
            out.append(f"<blockquote>{text_html(quote)}</blockquote>")
        add((q.get("comment") or [""])[0])
    if not pos:
        return text, text_html(text)
    add(text[pos:])
    return "\n\n".join(plain), "".join(out)


# Citing a reply from the device: you select words in the thread view, and the bridge
# finds the reply they came from and builds the same citation link as the app's Cite
# (packages/shared/src/assistantCitations.ts). Offsets count UTF-16 units of the reply's
# rendered text with whitespace runs squeezed to one space, as the app's do.
CITE_CONTEXT = 32  # ASSISTANT_CITATION_CONTEXT_LENGTH
CITE_MAX = 8000  # ASSISTANT_CITATION_MAX_TEXT_LENGTH
_BLOCK_TAG = re.compile(r"</?(?:p|li|ul|ol|h\d|pre|blockquote|table|tr|th|td|hr|div)\b[^>]*>|<br\s*/?>", re.I)
_TAG = re.compile(r"<[^>]+>")
# What MuPDF draws for list items but isn't in the text: bullets and item numbers.
_MARKER = re.compile(r"^(?:\d+[.)]|[•◦▪‣·\-])$")
def _symbol(c: str) -> bool:
    return not c.isalnum() and not c.isspace()


def _symbols_at(s: str, end: bool) -> int:
    """How many symbols `s` starts (or, with `end`, ends) with."""
    n = 0
    for c in (reversed(s) if end else s):
        if not _symbol(c):
            break
        n += 1
    return n


def rendered_text(md: str) -> str:
    """A reply's text as the app reads it from the page: text only, a newline between blocks."""
    out = _TAG.sub("", _BLOCK_TAG.sub("\n", to_html(md)))
    return re.sub(r"\n\s*\n+", "\n", html.unescape(out)).strip()


def _u16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _clip_u16(s: str, limit: int, keep_end: bool) -> str:
    while _u16(s) > limit:
        s = s[1:] if keep_end else s[:-1]
    return s


def find_quote(text: str, selected: str) -> tuple[int, int] | None:
    """Where the words you selected are in `text` (code point offsets), or None. Spacing,
    punctuation and case are ignored, since MuPDF hands back words joined by spaces."""
    pos = [i for i, c in enumerate(text) if c.isalnum()]
    hay = "".join(text[i] for i in pos).lower()
    words = selected.split()
    for attempt in (words, [w for w in words if not _MARKER.match(w)]):
        needle = "".join(c for c in "".join(attempt) if c.isalnum()).lower()
        if not needle:
            continue
        at = hay.rfind(needle)
        if at < 0:
            continue
        start, end = pos[at], pos[at + len(needle) - 1] + 1
        # Take in symbols the selection starts or ends with ("(this)", "done.", "2 →"),
        # across the spaces between, as long as the reply has them there too.
        joined = "".join(attempt)
        lead, trail = _symbols_at(joined, False), _symbols_at(joined, True)
        i = start
        while lead and i > 0 and (text[i - 1].isspace() or _symbol(text[i - 1])):
            i -= 1
            if not text[i].isspace():
                start, lead = i, lead - 1
        i = end
        while trail and i < len(text) and (text[i].isspace() or _symbol(text[i])):
            i += 1
            if not text[i - 1].isspace():
                end, trail = i, trail - 1
        return start, end
    return None


def citation_selector(text: str, start: int, end: int) -> dict:
    """Port of createAssistantTextSelector (apps/web/src/lib/assistantTextSelection.ts)."""
    squeeze = lambda s: re.sub(r"\s+", " ", s)  # noqa: E731
    normalized = squeeze(text)
    a = _u16(squeeze(text[:start]))
    if start > 0 and text[start - 1].isspace() and text[start].isspace():
        a -= 1
    b = _u16(squeeze(text[:end]))
    units = normalized.encode("utf-16-le")
    before = units[: a * 2].decode("utf-16-le", "ignore")
    after = units[b * 2:].decode("utf-16-le", "ignore")
    return {"text": text[start:end], "start": a, "end": b,
            "prefix": _clip_u16(before[-CITE_CONTEXT:], CITE_CONTEXT, True),
            "suffix": _clip_u16(after[:CITE_CONTEXT], CITE_CONTEXT, False)}


def citation_href(environment_id: str, thread_id: str, message_id: str, sel: dict,
                  comment: str | None = None) -> str:
    """formatAssistantCitationHref."""
    path = "/".join(urllib.parse.quote(p, safe="") for p in (environment_id, thread_id, message_id))
    query = {"text": sel["text"], "start": str(sel["start"]), "end": str(sel["end"]),
             "prefix": sel["prefix"], "suffix": sel["suffix"]}
    if comment is not None:
        query["comment"] = comment
    return f"t3-citation://v1/{path}?{urllib.parse.urlencode(query)}"


def citation_link(href: str) -> str:
    """serializeAssistantCitation: the app only recognizes this exact label."""
    return f"[Assistant quote]({href})"


_KEEP_WHEN_FOLDED = {"user_message", "notification", "user_input_request", "proposed_plan"}


def format_duration(ms: float) -> str:
    """Port of T3's formatDuration (packages/shared/src/orchestrationTiming.ts)."""
    if ms < 0:
        return "0ms"
    if ms < 1000:
        return f"{max(1, round(ms))}ms"
    if ms < 10_000:
        return f"{round(ms / 100) / 10:g}s"
    total = round(ms / 1000)
    if total < 60:
        return f"{total}s"
    h, m, sec = total // 3600, (total % 3600) // 60, total % 60
    parts = ([f"{h}h"] if h else []) + ([f"{m}m"] if m else []) + ([f"{sec}s"] if (sec or m) else [])
    return " ".join(parts)


def _ts(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def fold_runs(items: list[dict], live_run: str | None = None,
              expanded: frozenset[str] = frozenset()) -> list[dict]:
    """Hide the work of finished runs behind a fold marker item.

    `live_run`: the run still going (never folded). `expanded`: short ids of runs the
    user opened; those keep all items, with the marker shown as open.
    """
    groups: dict[object, list[dict]] = {}
    for i, it in enumerate(items):
        groups.setdefault(it.get("runId") or ("norun", i), []).append(it)
    out: list[dict] = []
    for run, its in groups.items():
        if not isinstance(run, str) or run == live_run or any(
                it.get("type") in ("run_interrupt_result", "error")
                or (it.get("type") == "assistant_message" and it.get("streaming")) for it in its):
            out += its  # live, stopped, or failed runs stay open, as in the web UI
            continue
        terminal = max((n for n, it in enumerate(its) if it.get("type") == "assistant_message"
                        and (it.get("text") or "").strip()), default=None)
        hidden = set()
        for n, it in enumerate(its):
            kind = it.get("type")
            if n == terminal or kind in _KEEP_WHEN_FOLDED or kind in _SILENT:
                continue
            if kind == "subagent" and it.get("status") not in _SUBAGENT_DONE:
                continue  # a subagent still working stays visible, as in the web UI
            if terminal is not None and n > terminal and kind not in _FOLDABLE_AFTER_REPLY:
                continue  # notes after the final reply stay visible
            hidden.add(n)
        if not hidden:
            out += its
            continue
        starts = [t for t in (_ts(it.get("startedAt")) for it in its) if t]
        ends = [t for t in (_ts(it.get("completedAt") or it.get("updatedAt")) for it in its) if t]
        label = "Worked"
        if starts and ends:
            label = f"Worked for {format_duration((max(ends) - min(starts)).total_seconds() * 1000)}"
        rshort = short_id(run)
        is_open = rshort in expanded
        first = min(hidden)
        for n, it in enumerate(its):
            if n == first:
                out.append({"type": _FOLD, "ordinal": it.get("ordinal", 0), "run": rshort,
                            "label": label, "expanded": is_open})
            if n in hidden and not is_open:
                continue
            out.append(it)
    return out


_REASON_LINK = re.compile(r"`(https?://[^`\s]+)`|<(https?://[^>\s]+)>|\]\((https?://[^)\s]+)\)|"
                          r"(https?://[^\s<>\"'`\[\]]+)", re.I)


def secret_request_link(item: dict) -> str | None:
    """The page a secret request points to: its url, or the single link in its reason
    (like T3's secretRequestLink). http(s) only."""
    url = item.get("url")
    if not url:
        found = {next(g for g in m.groups() if g).rstrip(".,;:!?)")
                 for m in _REASON_LINK.finditer(item.get("reason") or "")}
        url = found.pop() if len(found) == 1 else None
    return url if url and re.match(r"^https?://[^/\s]+", url) else None


def _md_image(image_ref):
    if not image_ref:
        return None
    return lambda src, alt: image_ref("path", src, alt)


# Image MIME types T3 serves from tool output (isProviderSendTurnSupportedImageMimeType).
_TOOL_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
_MAX_TOOL_OUTPUT_IMAGES = 8  # MAX_TOOL_OUTPUT_IMAGES in T3


def tool_output_images(output) -> int:
    """How many images a tool's output carries, counted the way T3 numbers them for
    its tool-output-image assets (packages/shared/src/toolOutput.ts)."""
    if isinstance(output, list):
        blocks = output
    elif isinstance(output, dict) and isinstance(output.get("content"), list):
        blocks = output["content"]
    else:
        blocks = [output]
    n = 0
    for b in blocks:
        if not isinstance(b, dict) or b.get("type") != "image":
            continue
        src = b.get("source") if isinstance(b.get("source"), dict) else None
        if src is not None and src.get("type") != "base64":
            continue
        mime = (src.get("media_type") if src is not None else b.get("mimeType")) or ""
        if str(mime).lower() not in _TOOL_IMAGE_TYPES:
            continue
        n += 1
        if n == _MAX_TOOL_OUTPUT_IMAGES:
            break
    return n


def _tool_image_links(item: dict, image_ref) -> list[str]:
    """Links to the images a tool returned (browser and device screenshots, images it read)."""
    count = tool_output_images(item.get("output"))
    if not count or not item.get("id"):
        return []
    viewed = item.get("viewedImagePath")
    label = _base(viewed) if viewed else "screenshot"
    links = []
    for index in range(count):
        name = label if count == 1 else f"{label} {index + 1}"
        link = image_ref("tool-output", (item["id"], index), name)
        if link:
            links.append(link)
    return links


def _attachment_images(item: dict, image_ref) -> str:
    out = []
    for a in item.get("attachments") or []:
        if not isinstance(a, dict) or a.get("type") != "image":
            continue
        name = a.get("name") or ""
        out.append((image_ref and image_ref("attachment", a, name)) or image_placeholder(name))
    return "".join(f"<p>{x}</p>" for x in out)


_SUBAGENT_STATE = {"completed": "done", "failed": "failed", "cancelled": "stopped",
                   "interrupted": "stopped", "running": "working", "pending": "starting"}


def _subagent_entry(item: dict, child_info) -> dict:
    """A subagent's line: its task and state, linked to its thread when it has one.
    `child_info(long id)` → (short id, state) for threads the bridge knows, else None."""
    title = item.get("title") or (item.get("prompt") or "").strip().split("\n")[0][:80] or "Subagent"
    child = item.get("childThreadId")
    info = child_info(child) if (child and child_info) else None
    state = info[1] if info else _SUBAGENT_STATE.get(item.get("status"), item.get("status") or "")
    label = {"needs_you": "needs you", "idle": "done"}.get(state, state)
    text = f"Agent: {title}" + (f" · {label}" if label else "")
    body = html.escape(text)
    entry = {"o": item.get("ordinal", 0), "role": "subagent", "text": text, "state": state}
    if info:
        entry["thread"] = info[0]
        body = f'<a href="t3:thread:{info[0]}">{body} ›</a>'
    entry["html"] = f"<p>{body}</p>"
    return entry


_FILE_KIND = {"added": " (new)", "deleted": " (deleted)", "renamed": " (renamed)"}


def changed_files(files: list[dict], open_: bool, key: str) -> tuple[str, str]:
    """(text, html) for a turn's changed files, as the app's Changed files card: one
    line, "▸ 3 files changed · +120 −30", that opens into the list. `key` is what
    the line's link expands (t3:run:<key>)."""
    adds = sum(f.get("additions") or 0 for f in files)
    dels = sum(f.get("deletions") or 0 for f in files)
    n = len(files)
    head = f"{'▾' if open_ else '▸'} {n} file{'s' if n != 1 else ''} changed · +{adds} −{dels}"
    lines = [f"{f.get('path', '?')}{_FILE_KIND.get(f.get('kind') or '', '')} "
             f"+{f.get('additions') or 0} −{f.get('deletions') or 0}" for f in files] if open_ else []
    text = "\n".join([head] + lines)
    body = "".join(f"<li>{html.escape(line)}</li>" for line in lines)
    return text, (f'<div class="files"><p><a href="t3:run:{key}">{html.escape(head)}</a></p>'
                  + (f"<ul>{body}</ul>" if body else "") + "</div>")


_THOUGHT_HEADING = re.compile(r"^\s*\*\*([^*\r\n]+)\*\*[ \t]*\r?(?:\n|$)")
_SENTENCE_END = re.compile(r"[.?!][\"'”’)]?(?=\s)")


def thought_line(text: str) -> str:
    """A thought's high-level line, as T3's live row shows it (liveThoughtLine): its bold
    heading when it opens with one, else its first sentence."""
    m = _THOUGHT_HEADING.match(text or "")
    line = m.group(1) if m else (text or "")
    line = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", line)
    line = re.sub(r"^[ \t]*(?:#{1,6}|[-*+]|\d+\.)[ \t]+", "", line, flags=re.M)
    line = re.sub(r"`+|\*\*|~~", "", line)
    line = re.sub(r"(^|[^\w*])[*_]([^*_\n]+)[*_](?![\w*])", r"\1\2", line)
    line = " ".join(line.split())
    if not m:
        end = _SENTENCE_END.search(line)
        if end:
            line = line[: end.end()]
    return line if len(line) <= THOUGHT_MAX else line[: THOUGHT_MAX - 1] + "…"


def render_items(items: list[dict], child_info=None, image_ref=None,
                 expanded: frozenset[str] = frozenset(), live_run: str | None = None) -> list[dict]:
    """Turn items → entries [{o, role: you|agent|tool|note|subagent|fold, text, html}],
    tool runs collapsed. `child_info` resolves subagent threads (see _subagent_entry).
    `image_ref(kind, source, alt)` returns HTML for an image ("path": a file an agent
    reply refers to; "attachment": an image attached to a message), or None.

    `o` is the ordinal of the entry's last item, so `o > cursor` finds new entries.
    In-progress assistant text is left out; it appears once it finishes. With
    `live_run`, that run's still-running steps are left out too (live_activity shows them),
    and each of its thoughts shows as one line (role "thought"), between the steps.
    A turn's changed files (its checkpoint) go under its last reply, folded unless
    `expanded` has "f" + the run's short id.
    """
    # Each run's changed files, and the reply they go under.
    files_by_run: dict[str, list[dict]] = {}
    last_reply: dict[str, int] = {}
    for it in items:
        run = it.get("runId")
        if not run:
            continue
        if it.get("type") == "checkpoint" and it.get("files"):
            files_by_run[run] = it["files"]
        elif (it.get("type") == "assistant_message" and not it.get("streaming")
              and strip_replies(it.get("text", "")).strip()):
            last_reply[run] = it.get("ordinal", 0)
    entries: list[dict] = []
    group: list[tuple[str, list[str], bool]] = []
    group_o = 0

    group_images: list[str] = []  # links to images in this run of tool calls

    def flush():
        nonlocal group, group_images
        if group:
            line = summarize_tools(group)
            body = html.escape(line, quote=False)
            if group_images:
                shown = group_images[:6]
                more = len(group_images) - len(shown)
                body += " · " + ", ".join(shown) + (f" +{more}" if more > 0 else "")
            entries.append({"o": group_o, "role": "tool", "text": line, "html": f"<p>{body}</p>"})
            group = []
            group_images = []

    for item in items:
        kind = item.get("type")
        o = item.get("ordinal", 0)
        if kind == _FOLD:
            flush()
            mark = "▾" if item["expanded"] else "▸"
            text = f"{mark} {item['label']}"
            entries.append({"o": o, "role": "fold", "run": item["run"], "expanded": item["expanded"],
                            "text": text,
                            "html": f'<p><a href="t3:run:{item["run"]}">{html.escape(text)}</a></p>'})
            continue
        if kind == "subagent":
            flush()
            entries.append(_subagent_entry(item, child_info))
            continue
        if kind in _TOOL_KINDS:
            if live_run and item.get("runId") == live_run and item.get("status") in _OPEN:
                continue
            tool = describe_tool(item)
            if tool is not None:
                group.append((tool[0], tool[1], item.get("status") != "failed"))
                group_o = o
                if image_ref and kind == "dynamic_tool":
                    group_images += _tool_image_links(item, image_ref)
            continue
        if kind == "reasoning" and live_run and item.get("runId") == live_run:
            line = thought_line(item.get("text") or "")
            if line:
                flush()
                entries.append({"o": o, "role": "thought", "text": line,
                                "html": f"<p>{html.escape(line, quote=False)}</p>"})
            continue
        if kind in _SILENT:
            continue
        if kind == "assistant_message":
            if item.get("streaming"):
                continue
            body = strip_replies(item.get("text", ""))
            if not body.strip():
                continue
            flush()
            entry = {"o": o, "role": "agent", "text": clean_text(body),
                     "html": to_html(body, image=_md_image(image_ref))}
            run = item.get("runId")
            if run in files_by_run and last_reply.get(run) == o:
                key = "f" + short_id(run)
                text, files_html = changed_files(files_by_run[run], key in expanded, key)
                entry["text"] += "\n" + text
                entry["html"] += files_html
            entries.append(entry)
        elif kind == "proposed_plan":
            if item.get("streaming"):
                continue
            flush()
            plan = item.get("markdown", "")
            # Plans usually open with their own heading ("# Plan: …"); add one if not.
            titled = plan.lstrip().startswith("#")
            entries.append({"o": o, "role": "agent",
                            "text": ("" if titled else "Plan:\n") + clean_text(plan),
                            "html": ("" if titled else "<h4>Plan</h4>")
                            + to_html(plan, image=_md_image(image_ref))})
        elif kind == "user_message":
            text = item.get("text", "").strip()
            if text.startswith(PLAN_PROMPT):
                text = "Implement the plan."  # the rest repeats the plan shown just above
            has_image = any(isinstance(a, dict) and a.get("type") == "image"
                            for a in item.get("attachments") or [])
            if not text and not has_image:
                continue
            flush()
            if item.get("createdBy", "user") == "user":
                plain, body = user_message(text)
                entries.append({"o": o, "role": "you", "text": plain,
                                "html": body + _attachment_images(item, image_ref)})
            else:
                # Sent by an agent or by T3 (task prompts, wake-ups). Shown, but marked.
                clipped = text if len(text) <= 600 else text[:599] + "…"
                entries.append({"o": o, "role": "note", "text": clipped, "html": text_html(clipped)})
        else:
            open_ = item.get("status") in ("idle", "pending", "running", "waiting")
            if kind == "secret_request" and item.get("secretStatus") == "pending" and \
                    (item.get("_visibility") or "local") == "local":
                continue  # the view's "Needs you" box asks for it
            if open_ and (kind == "approval_request" or (
                    kind == "user_input_request" and not (item.get("questionAnswer") or {}).get("answers"))):
                continue  # still waiting: the view's "Needs you" box shows it
            note = _note(item)
            if note is None:
                if kind in _SILENT or kind is None:
                    continue
                # Unknown kind: show that something happened rather than hide it.
                group.append((str(kind).replace("_", " "), [], item.get("status") != "failed"))
                group_o = o
                continue
            flush()
            entries.append({"o": o, "role": "note", "text": note, "html": text_html(note)})
    flush()
    return entries


# ---- live activity ----------------------------------------------------------
# Like the app's live row under a working turn: the step running now ("Running make")
# and the reply it's writing. (The turn's thoughts are entries; see render_items.)

_LIVE_VERB = {"ran": "Running", "read": "Reading", "edited": "Editing", "searched": "Searching",
              "fetched": "Fetching", "delegated": "Delegating", "used": "Using"}
_OPEN = ("pending", "running", "waiting")
THOUGHT_MAX = 280
DRAFT_MAX = 4000


def _clip_end(text: str, limit: int) -> str:
    """The end of `text` (the newest part), cut at a word."""
    if len(text) <= limit:
        return text
    tail = text[-limit:]
    cut = tail.find(" ")
    return "…" + (tail[cut + 1:] if 0 <= cut < 40 else tail)


def live_activity(items: list[dict], live_run: str | None, started_at=None, now=None) -> dict | None:
    """{now, draft_text, draft_html, elapsed} for the running turn, or None.
    `elapsed` is whole minutes ("4m"), so it changes the view at most once a minute."""
    if not live_run:
        return None
    run = [it for it in items if it.get("runId") == live_run]
    current = draft = None
    for it in run:
        kind = it.get("type")
        if kind in _TOOL_KINDS and it.get("status") in _OPEN:
            tool = describe_tool(it)
            if tool is not None:
                current = tool
        elif kind == "assistant_message":
            draft = it if it.get("streaming") else None
    live: dict = {}
    if current:
        verb, objs = current
        live["now"] = f"{_LIVE_VERB.get(verb, verb.capitalize())} {', '.join(objs[:3])}".strip()
    if draft is not None:
        body = strip_replies(draft.get("text") or "").strip()
        if body:
            body = _clip_end(body, DRAFT_MAX)
            live["draft_text"] = clean_text(body)
            live["draft_html"] = to_html(body)
    start = _ts(started_at) if started_at else None
    if start is None:
        start = min((t for t in (_ts(it.get("startedAt")) for it in run if it.get("startedAt")) if t),
                    default=None)
    if start is not None:
        current_time = now or datetime.now(start.tzinfo)
        minutes = int((current_time - start).total_seconds() // 60)
        live["elapsed"] = f"{minutes // 60}h {minutes % 60}m" if minutes >= 60 else f"{max(minutes, 0)}m"
    return live or None


def preview(entries: list[dict], width: int = 80) -> str:
    """Last agent line, for the thread list."""
    for e in reversed(entries):
        if e["role"] in ("agent", "note"):
            line = " ".join(e["text"].split())
            return line if len(line) <= width else line[: width - 1] + "…"
    return ""
