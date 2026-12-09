# Claude Session Browser

A local web app for browsing and deleting Claude Code sessions on this computer.

```
claude-sessions                       # from any folder; opens your browser
claude-sessions --port 9000 --no-browser
```

`claude-sessions` is a link in `~/.local/bin` that points to `server.py`. The script runs through `uv`. It has no dependencies, so `uv run server.py` or `python3 server.py` also work. It listens on 127.0.0.1 only, and each run creates a secret token in the URL it prints.

## What it scans
- Every Claude config folder in your home directory: `~/.claude`, `~/.claude-*` and `$CLAUDE_CONFIG_DIR`. It reads `projects/<folder>/<session>.jsonl`, which is where transcripts live.
- Claude's temp folder `/tmp/claude-<uid>/`: per-session temp folders and scratchpads.

## What deleting a session removes
- The transcript (`.jsonl`)
- The session's side folder (subagent logs, saved tool output)
- `file-history/<id>`, `session-env/<id>` and `todos/<id>*.json`
- `/tmp/claude-<uid>/<project>/<id>`

Every deletion asks you to type `delete` to confirm. You can't delete a session that is still running. That covers sessions listed in `sessions/*.json` and any session folder a live process still has files open in. The second check catches the old session after a `/clear`. The server only deletes paths it builds itself, all inside the folders above, and it ignores any path sent from the browser.

**Temp leftovers** lists scratchpads, plus temp folders whose transcript no longer exists.

Not touched: `history.jsonl` (your prompt history for the up-arrow), because running sessions append to it.
