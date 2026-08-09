#!/usr/bin/env python3
"""Interactive finder for Claude Code sessions under ~/.claude/projects.

Filter-as-you-type TUI over every session transcript. Type to narrow by title,
prompt, git branch, project, or cwd; Enter resumes the chosen session via
`claude --resume`. Ctrl-D toggles full-text (deep) search over message bodies.

Usage:
  session_finder.py                  # interactive TUI, fast index
  session_finder.py auth bug         # TUI pre-seeded with a query
  session_finder.py --deep auth      # TUI with full-text search on
  session_finder.py --print auth     # one-shot ranked plain-text list
  session_finder.py --reindex        # force a full cache rebuild
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, asdict
from pathlib import Path

# Lines longer than this are skipped before json.loads during the fast pass, so a
# 30MB tool-result blob never gets parsed just to find a title.
FAST_LINE_LIMIT = 200_000
CACHE_NAME = ".session-index.json"


def projects_root() -> Path:
    """Resolve the Claude Code projects directory.

    Honors CLAUDE_CONFIG_DIR (Claude Code's own override) first, then falls back
    to ~/.claude.
    """
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    if cfg:
        root = Path(cfg).expanduser() / "projects"
    else:
        root = Path.home() / ".claude" / "projects"
    return root


def cache_path() -> Path:
    return projects_root().parent / CACHE_NAME


@dataclass
class Session:
    session_id: str
    path: str
    project: str
    cwd: str
    git_branch: str
    title: str
    first_prompt: str
    last_prompt: str
    mtime: float

    # Haystacks by weight tier, built lazily for scoring.
    def _tiers(self) -> list[tuple[float, str]]:
        return [
            (5.0, f"{self.title}"),
            (3.0, f"{self.first_prompt} {self.last_prompt}"),
            (1.5, f"{self.git_branch} {self.project} {self.cwd}"),
        ]


def _oneline(text: str) -> str:
    """Collapse all whitespace runs to single spaces for single-line display."""
    return " ".join(text.split())


def _extract_text(content) -> str:
    """Flatten a message `content` field (str or list of blocks) to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                parts.append(b.get("text", ""))
            elif isinstance(b, str):
                parts.append(b)
        return " ".join(parts)
    return ""


def index_file(path: Path) -> Session | None:
    """Fast pass: read a session transcript for metadata only.

    Reads line by line, skipping oversized lines, and stops early once title,
    first prompt, branch, and cwd are known (last-prompt records are small and
    cheap, so we let the loop run to the end to catch them without heavy parsing).
    """
    session_id = path.stem
    title = ""
    slug = ""
    first_prompt = ""
    last_prompt = ""
    git_branch = ""
    cwd = ""

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if len(line) > FAST_LINE_LIMIT:
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                t = o.get("type")
                if t == "ai-title":
                    title = o.get("aiTitle") or title
                elif t == "last-prompt":
                    last_prompt = o.get("lastPrompt") or last_prompt
                elif t == "user":
                    if not slug:
                        slug = o.get("slug") or ""
                    if not git_branch:
                        git_branch = o.get("gitBranch") or ""
                    if not cwd:
                        cwd = o.get("cwd") or ""
                    if not first_prompt:
                        msg = o.get("message") or {}
                        txt = _extract_text(msg.get("content")).strip()
                        # Skip synthetic/system-injected user turns that start with a tag.
                        if txt and not txt.startswith("<"):
                            first_prompt = txt
    except OSError:
        return None

    if not (title or first_prompt or last_prompt):
        # Nothing human-readable — likely an empty/aborted session. Still index it
        # by id so it's findable, but with a placeholder title.
        title = slug or session_id

    display_title = _oneline(title or first_prompt or slug or session_id)
    first_prompt = _oneline(first_prompt)
    last_prompt = _oneline(last_prompt)
    project = Path(cwd).name if cwd else path.parent.name

    return Session(
        session_id=session_id,
        path=str(path),
        project=project,
        cwd=cwd,
        git_branch=git_branch,
        title=display_title[:200],
        first_prompt=first_prompt[:500],
        last_prompt=last_prompt[:500],
        mtime=path.stat().st_mtime,
    )


def deep_text(path: Path) -> str:
    """Full-text pass: concatenate all user + assistant text for deep search."""
    parts: list[str] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if len(line) > FAST_LINE_LIMIT * 5:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if o.get("type") in ("user", "assistant"):
                    msg = o.get("message") or {}
                    parts.append(_extract_text(msg.get("content")))
    except OSError:
        return ""
    return " ".join(parts)


def read_transcript(path: Path, max_turns: int = 400) -> list[tuple[str, str]]:
    """Return ordered (role, text) turns for a session, for the preview pane.

    Only user/assistant turns with visible text are kept; synthetic user turns
    that are wholly a system/tool tag (start with '<') are skipped.
    """
    turns: list[tuple[str, str]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if len(line) > FAST_LINE_LIMIT * 5:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if o.get("type") not in ("user", "assistant"):
                    continue
                msg = o.get("message") or {}
                text = _oneline(_extract_text(msg.get("content")))
                if not text:
                    continue
                role = msg.get("role") or o.get("type")
                if role == "user" and text.startswith("<"):
                    continue
                turns.append((role, text))
                if len(turns) >= max_turns:
                    break
    except OSError:
        pass
    return turns


def load_cache() -> dict:
    p = cache_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def save_cache(entries: dict) -> None:
    try:
        cache_path().write_text(json.dumps(entries))
    except OSError:
        pass  # cache is a nicety, not required


def build_index(reindex: bool = False) -> list[Session]:
    """Build the session index, reusing cached entries whose mtime is unchanged."""
    root = projects_root()
    if not root.exists():
        sys.stderr.write(f"No Claude projects directory found at {root}\n")
        sys.exit(1)

    cache = {} if reindex else load_cache()
    fresh: dict[str, dict] = {}
    sessions: list[Session] = []

    for jsonl in root.glob("*/*.jsonl"):
        key = str(jsonl)
        try:
            mtime = jsonl.stat().st_mtime
        except OSError:
            continue
        cached = cache.get(key)
        if cached and cached.get("mtime") == mtime:
            fresh[key] = cached
            sessions.append(Session(**cached))
            continue
        s = index_file(jsonl)
        if s is None:
            continue
        fresh[key] = asdict(s)
        sessions.append(s)

    save_cache(fresh)
    sessions.sort(key=lambda s: s.mtime, reverse=True)
    return sessions


def score(s: Session, terms: list[str], deep_cache: dict[str, str] | None) -> float:
    """AND-match all terms; sum weighted field hits. 0 means no match."""
    total = 0.0
    for weight, hay in s._tiers():
        low = hay.lower()
        for term in terms:
            if term in low:
                total += weight
    # Every term must appear somewhere (title+prompts+meta, or deep body).
    combined = " ".join(h for _, h in s._tiers()).lower()
    if deep_cache is not None:
        combined += " " + deep_cache.get(s.path, "").lower()
        for term in terms:
            if term in deep_cache.get(s.path, "").lower():
                total += 0.5
    for term in terms:
        if term not in combined:
            return 0.0
    return total


def filter_sessions(
    sessions: list[Session], query: str, deep_cache: dict[str, str] | None
) -> list[Session]:
    terms = [t for t in query.lower().split() if t]
    if not terms:
        return sessions
    scored = []
    for s in sessions:
        sc = score(s, terms, deep_cache)
        if sc > 0:
            scored.append((sc, s.mtime, s))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [s for _, _, s in scored]


def build_deep_cache(sessions: list[Session]) -> dict[str, str]:
    return {s.path: deep_text(Path(s.path)) for s in sessions}


def rel_time(ts: float) -> str:
    delta = max(0, time.time() - ts)
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    if delta < 86400 * 30:
        return f"{int(delta // 86400)}d ago"
    return f"{int(delta // (86400 * 30))}mo ago"


# ---------------------------------------------------------------------------
# One-shot plain-text output
# ---------------------------------------------------------------------------

def print_results(sessions: list[Session], query: str, deep: bool) -> None:
    deep_cache = build_deep_cache(sessions) if deep else None
    results = filter_sessions(sessions, query, deep_cache)
    if not results:
        print("No matching sessions.")
        return
    for s in results:
        print(f"{s.session_id}  {rel_time(s.mtime):>7}  [{s.project}]  {s.title}")
        if s.git_branch:
            print(f"           branch: {s.git_branch}  cwd: {s.cwd}")
    print(f"\n{len(results)} match(es).")


# ---------------------------------------------------------------------------
# Curses TUI
# ---------------------------------------------------------------------------

def _wrap(text: str, width: int) -> list[str]:
    """Word-wrap a single line to width; always returns at least one line."""
    if width < 1:
        return [text]
    words = text.split(" ")
    lines: list[str] = []
    cur = ""
    for word in words:
        if not cur:
            cur = word
        elif len(cur) + 1 + len(word) <= width:
            cur += " " + word
        else:
            lines.append(cur)
            cur = word
        # A single word longer than width: hard-split it.
        while len(cur) > width:
            lines.append(cur[:width])
            cur = cur[width:]
    lines.append(cur)
    return lines


def preview_session(stdscr, session: "Session") -> str:
    """Full-screen scrollable transcript preview with in-thread search.

    Returns 'resume' if the user chose to resume from here, else 'back'.
    `/` searches within the thread; n / N jump between matches.
    """
    import curses

    try:
        curses.curs_set(0)  # read-only view: hide the cursor
    except curses.error:
        pass
    try:
        curses.init_pair(3, curses.COLOR_BLACK, curses.COLOR_YELLOW)
    except curses.error:
        pass

    turns = read_transcript(Path(session.path))

    def render_lines(width: int) -> list[tuple[str, int]]:
        """Build (text, attr_key) rows. attr_key: 0=user label,1=assistant label,2=body."""
        rows: list[tuple[str, int]] = []
        if not turns:
            rows.append(("(no readable messages in this session)", 2))
            return rows
        for role, text in turns:
            label = "You" if role == "user" else "Claude"
            rows.append((f"{label}:", 0 if role == "user" else 1))
            for wl in _wrap(text, width):
                rows.append(("  " + wl, 2))
            rows.append(("", 2))
        return rows

    def prompt_search() -> str:
        """Read a search string at the footer; Esc cancels (returns '')."""
        curses.curs_set(1)
        buf = ""
        while True:
            h, w = stdscr.getmaxyx()
            line = f"/{buf}"
            try:
                stdscr.addnstr(h - 1, 0, line.ljust(w - 1), w - 1, curses.A_REVERSE)
                stdscr.move(h - 1, min(len(line), w - 1))
            except curses.error:
                pass
            stdscr.refresh()
            c = stdscr.getch()
            if c == 27:  # Esc
                return ""
            if c in (curses.KEY_ENTER, 10, 13):
                return buf
            if c in (curses.KEY_BACKSPACE, 127, 8):
                buf = buf[:-1]
            elif 32 <= c <= 126:
                buf += chr(c)

    top = 0
    term = ""              # active search term (lowercased)
    matches: list[int] = []  # row indices containing the term
    match_pos = -1         # index into `matches`
    last_w = -1

    def recompute_matches(rows):
        nonlocal matches, match_pos
        matches = [i for i, (t, _) in enumerate(rows) if term and term in t.lower()]
        match_pos = 0 if matches else -1

    while True:
        h, w = stdscr.getmaxyx()
        stdscr.erase()
        title = f"{session.title}"
        stdscr.addnstr(0, 0, title[: w - 1], w - 1, curses.A_BOLD)
        sub = f"[{session.project}]  {session.git_branch}  {rel_time(session.mtime)}"
        stdscr.addnstr(1, 0, sub[: w - 1], w - 1, curses.A_DIM)

        body_top = 3
        body_h = h - body_top - 1
        rows = render_lines(w - 2)
        if w != last_w:  # width changed -> row indices shifted; recompute matches
            recompute_matches(rows)
            last_w = w
        max_top = max(0, len(rows) - body_h)
        top = max(0, min(top, max_top))

        for i, (text, key) in enumerate(rows[top:top + body_h]):
            idx = top + i
            attr = curses.A_NORMAL
            try:
                if term and idx in matches:
                    attr = curses.color_pair(3)
                    if matches and idx == matches[match_pos]:
                        attr |= curses.A_BOLD
                elif key == 0:
                    attr = curses.color_pair(2) | curses.A_BOLD
                elif key == 1:
                    attr = curses.A_BOLD
            except curses.error:
                pass
            try:
                stdscr.addnstr(body_top + i, 0, text, w - 1, attr)
            except curses.error:
                pass

        if term:
            pos = f"{match_pos + 1}/{len(matches)}" if matches else "no matches"
            status = f"/{term}  [{pos}]  n/N next/prev  Esc/q back"
        else:
            more = "" if top >= max_top else "  (more below)"
            status = f"UP/DOWN/PgUp/PgDn scroll  / search  Enter/r resume  Esc/q back{more}"
        try:
            stdscr.addnstr(h - 1, 0, status, w - 1, curses.A_DIM)
        except curses.error:
            pass
        stdscr.refresh()

        def scroll_to_match():
            """Center the current match row in the viewport."""
            nonlocal top
            if matches:
                target = matches[match_pos]
                top = max(0, min(target - body_h // 2, max_top))

        ch = stdscr.getch()
        if ch in (27, ord("q")):  # Esc / q
            if term:  # first Esc clears the active search, then exits
                term = ""
                matches = []
                match_pos = -1
                continue
            return "back"
        elif ch in (curses.KEY_ENTER, 10, 13, ord("r")):
            return "resume"
        elif ch == ord("/"):
            entered = prompt_search()
            curses.curs_set(0)
            term = entered.lower()
            recompute_matches(rows)
            if matches:
                scroll_to_match()
        elif ch == ord("n") and matches:
            match_pos = (match_pos + 1) % len(matches)
            scroll_to_match()
        elif ch == ord("N") and matches:
            match_pos = (match_pos - 1) % len(matches)
            scroll_to_match()
        elif ch in (curses.KEY_DOWN, 14):
            top += 1
        elif ch in (curses.KEY_UP, 16):
            top -= 1
        elif ch in (curses.KEY_NPAGE, 6):  # PgDn / ^F
            top += body_h
        elif ch in (curses.KEY_PPAGE, 2):  # PgUp / ^B
            top -= body_h
        elif ch in (curses.KEY_HOME, ord("g")):
            top = 0
        elif ch in (curses.KEY_END, ord("G")):
            top = max_top


def run_tui(sessions: list[Session], initial_query: str, deep: bool) -> Session | None:
    import curses

    deep_cache = build_deep_cache(sessions) if deep else None

    def _tui(stdscr):
        nonlocal deep, deep_cache
        curses.curs_set(1)
        stdscr.keypad(True)
        try:
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)
            curses.init_pair(2, curses.COLOR_CYAN, -1)
        except curses.error:
            pass

        query = initial_query
        selected = 0
        results = filter_sessions(sessions, query, deep_cache)

        while True:
            h, w = stdscr.getmaxyx()
            stdscr.erase()

            mode = "deep" if deep_cache is not None else "fast"
            header = f"Search> {query}"
            stdscr.addnstr(0, 0, header, w - 1, curses.A_BOLD)

            list_top = 2
            list_h = h - list_top - 1
            if selected >= len(results):
                selected = max(0, len(results) - 1)
            # Scroll window around the selection.
            start = 0
            if selected >= list_h:
                start = selected - list_h + 1

            for i, s in enumerate(results[start:start + list_h]):
                idx = start + i
                y = list_top + i
                marker = "> " if idx == selected else "  "
                line = f"{marker}[{s.project}] {s.title}"
                meta = f"{rel_time(s.mtime)}  {s.git_branch}".strip()
                # Right-align meta if room.
                pad = w - 1 - len(line) - len(meta) - 1
                if pad > 1:
                    line = line + " " * pad + meta
                attr = curses.color_pair(1) if idx == selected else curses.A_NORMAL
                try:
                    stdscr.addnstr(y, 0, line.ljust(w - 1), w - 1, attr)
                except curses.error:
                    pass

            footer = (
                f"[{len(results)} match(es)]  ({mode})  "
                f"UP/DOWN select  Tab preview  Enter resume  ^D deep  Esc quit"
            )
            try:
                stdscr.addnstr(h - 1, 0, footer, w - 1, curses.A_DIM)
            except curses.error:
                pass

            stdscr.move(0, min(len(header), w - 1))
            stdscr.refresh()

            ch = stdscr.getch()
            if ch in (27,):  # Esc
                return None
            elif ch in (curses.KEY_ENTER, 10, 13):
                if results:
                    return results[selected]
            elif ch in (curses.KEY_UP, 16):  # up / ^P
                selected = max(0, selected - 1)
            elif ch in (curses.KEY_DOWN, 14):  # down / ^N
                selected = min(len(results) - 1, selected + 1)
            elif ch in (9, curses.KEY_RIGHT):  # Tab / Right -> preview
                if results:
                    action = preview_session(stdscr, results[selected])
                    try:
                        curses.curs_set(1)  # restore the list's search cursor
                    except curses.error:
                        pass
                    if action == "resume":
                        return results[selected]
            elif ch == 4:  # Ctrl-D -> toggle deep
                if deep_cache is None:
                    stdscr.addnstr(h - 1, 0, "Building full-text index...".ljust(w - 1), w - 1)
                    stdscr.refresh()
                    deep_cache = build_deep_cache(sessions)
                else:
                    deep_cache = None
                results = filter_sessions(sessions, query, deep_cache)
                selected = 0
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                query = query[:-1]
                results = filter_sessions(sessions, query, deep_cache)
                selected = 0
            elif ch == 21:  # Ctrl-U clear line
                query = ""
                results = filter_sessions(sessions, query, deep_cache)
                selected = 0
            elif 32 <= ch <= 126:
                query += chr(ch)
                results = filter_sessions(sessions, query, deep_cache)
                selected = 0

    return curses.wrapper(_tui)


def resume(session: Session, dry_run: bool = False) -> None:
    cmd = ["claude", "--resume", session.session_id]
    workdir = session.cwd if session.cwd and Path(session.cwd).is_dir() else None
    # Surface CLAUDE_CONFIG_DIR in the shown command so a copy-paste resumes the
    # same profile the finder was scoped to (it's inherited by subprocess anyway).
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    prefix = f"CLAUDE_CONFIG_DIR={cfg} " if cfg else ""
    shown = f"cd {workdir or '.'} && {prefix}claude --resume {session.session_id}"
    print(shown)
    if dry_run:
        return
    try:
        subprocess.run(cmd, cwd=workdir)
    except FileNotFoundError:
        sys.stderr.write(
            "\n`claude` not found on PATH. Run the command above manually.\n"
        )


def main() -> None:
    ap = argparse.ArgumentParser(description="Find and resume Claude Code sessions.")
    ap.add_argument("query", nargs="*", help="search terms")
    ap.add_argument("--deep", action="store_true", help="full-text search over message bodies")
    ap.add_argument("--print", dest="print_only", action="store_true",
                    help="print ranked results instead of the interactive TUI")
    ap.add_argument("--reindex", action="store_true", help="force a full cache rebuild")
    ap.add_argument("--dry-run", action="store_true", help="print the resume command but don't launch")
    args = ap.parse_args()

    sessions = build_index(reindex=args.reindex)
    if not sessions:
        print("No sessions found.")
        return

    query = " ".join(args.query)

    # Non-interactive when asked, or when stdout isn't a terminal.
    if args.print_only or not sys.stdout.isatty():
        print_results(sessions, query, args.deep)
        return

    picked = run_tui(sessions, query, args.deep)
    if picked is None:
        return
    resume(picked, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
