# agent-chat-search

Search local Codex, Claude Code, and Antigravity conversation transcripts and emit JSONL records.

## Install

```sh
uv tool install agent-chat-search
```

Or run directly without installing:

```sh
uvx agent-chat-search "keyword" --limit 10
```

## Usage

```sh
# Search by keyword across all sources
agent-chat-search "keyword" --limit 10

# Read a full session by ID or ID prefix
agent-chat-search --id SESSION_PREFIX --limit 0

# Filter by source and multiple roles
agent-chat-search --source codex --id SESSION_PREFIX --role user,context

# Narrow by working directory and modification window
agent-chat-search "keyword" --cwd . --since 7d

# Pipe to jq for compact display
agent-chat-search --id SESSION_PREFIX --limit 5 | jq -c '{role, text}'
```

## Supported Sources

- Codex (`~/.codex/sessions`, `~/.codex/archived_sessions`): `user`, `assistant`, `context`, `developer`
- Claude Code (`~/.claude/projects`): `user`, `assistant`, `context`
- Antigravity (`~/.gemini/antigravity-cli/conversations`, `~/.gemini/antigravity/conversations`): `user`, `assistant`

## Output Schema

Each stdout line is a JSON object:

```json
{"source": "codex", "session_id": "...", "path": "...", "location_kind": "line", "location": 14, "role": "user", "kind": "user.text", "text": "..."}
```

## Exit Codes

- `0`: matching messages found
- `1`: no matching messages
- `2`: invalid arguments or incomplete scan (one or more transcripts could not be read)
