# claude-code-session-finder

Interactive finder for your Claude Code sessions. Filter-as-you-type over every
session transcript under `~/.claude/projects`, then press Enter to jump straight
back into a conversation with `claude --resume`.

## Install

No dependencies — just Python 3 (uses only the standard library, including
`curses`).

### As a `claude-sessions` command (recommended)

Symlink the launcher into a directory on your `PATH` (e.g. `~/.local/bin`), then
type `claude-sessions` from anywhere — it reads like a `claude` subcommand and
tab-completes after `claude-`:

```bash
ln -s "$PWD/claude-sessions" ~/.local/bin/claude-sessions
claude-sessions          # interactive picker
claude-sessions auth     # pre-seeded query
```

> Note: `claude` itself has a fixed set of subcommands, so a true `claude sessions`
> can't be registered. `claude-sessions` (with a hyphen, git-plugin style) is the
> closest native-feeling equivalent.

### Or just alias it

```bash
alias sessions='python3 /path/to/claude-code-session-finder/session_finder.py'
```

## Usage

```bash
session_finder.py                  # interactive TUI, fast index
session_finder.py auth bug         # TUI pre-seeded with a query
session_finder.py --deep auth      # TUI with full-text search on
session_finder.py --print auth     # one-shot ranked plain-text list (pipeable)
session_finder.py --reindex        # force a full cache rebuild
session_finder.py --dry-run        # print the resume command instead of launching
```

### In the TUI

- **Type** to filter (all terms must match — AND).
- **Up / Down** (or Ctrl-P / Ctrl-N) to move the selection.
- **Tab** (or Right) to **preview** the highlighted session's messages before loading it.
- **Enter** to resume the highlighted session.
- **Ctrl-D** to toggle deep (full-text) search over all message bodies.
- **Ctrl-U** to clear the query, **Esc** to quit.

### In the preview

A scrollable read-only view of the conversation (You / Claude turns):

- **Up / Down / PgUp / PgDn** (and **g** / **G** for top / bottom) to scroll.
- **/** to search within the thread; matches are highlighted and the current
  position shows as `3/12`.
- **n** / **N** to jump to the next / previous match.
- **Enter** or **r** to resume this session.
- **Esc** or **q** to clear an active search, or go back to the list.

## How it works

Each session is stored as `~/.claude/projects/<encoded-cwd>/<session-id>.jsonl`.
The finder indexes, per session:

- `aiTitle` (the auto-generated title), falling back to the first user prompt or slug
- first user prompt and most recent prompt (`last-prompt`)
- git branch, project (cwd basename), and full cwd
- last-modified time (shown as a relative "2h ago")

The **fast** pass reads only small metadata records and skips oversized lines, so
even 30 MB transcripts index in milliseconds. Results are cached in
`~/.claude/.session-index.json` keyed by file mtime, so repeat launches are
near-instant; only changed sessions are re-read.

**Deep** mode (`--deep` or Ctrl-D) additionally scans every user/assistant
message body, catching anything ever said in a session at the cost of a slower
first query.

The projects directory is resolved from `$CLAUDE_CONFIG_DIR/projects` if set,
otherwise `~/.claude/projects`.

## Multiple config profiles

If you run Claude Code against separate config directories (via
`CLAUDE_CONFIG_DIR`, e.g. one profile per client or account), the finder scopes
to whichever profile is set — and a resumed session carries that
`CLAUDE_CONFIG_DIR` through, so you land back in the right profile:

```bash
CLAUDE_CONFIG_DIR=~/.claude-work claude-sessions        # browse the "work" profile
CLAUDE_CONFIG_DIR=~/.claude-work claude-sessions --deep oauth
```

Each profile keeps its own cache (`$CLAUDE_CONFIG_DIR/.session-index.json`), so
they never mix.

If you have a wrapper that launches Claude Code per profile, you can add a
`sessions` verb that routes to the finder with the matching config dir. For a
wrapper like `claude.sh {profile} <args...>`:

```bash
if [ "$2" = "sessions" ]; then
  CLAUDE_CONFIG_DIR=~/.claude-"$1" python3 /path/to/session_finder.py "${@:3}"
else
  CLAUDE_CONFIG_DIR=~/.claude-"$1" claude "${@:2}"
fi
```

Then `claude.sh work sessions` browses the "work" profile's sessions.
