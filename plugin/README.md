# Video Review OS — harness plugin

One source of truth, installable into any agent harness. The skills use the open Agent
Skills format (`SKILL.md`), and the MCP server is stdlib-only Python over stdio, so the
same directory works in Claude Code, Codex CLI, Gemini CLI, Cursor, and Copilot.

```
plugin/
├── AGENTS.md                  context file (symlink CLAUDE.md → AGENTS.md if your harness wants that name)
├── .claude-plugin/plugin.json Claude Code plugin manifest
├── gemini-extension.json      Gemini CLI extension manifest
├── commands/                  slash commands
├── mcp/server.py              MCP server (stdio, standard library only)
└── skills/                    portable skills
    ├── video-review-os/          the pipeline, artifacts, and invariants
    ├── video-perception/         visual attributes and vertical reframing
    ├── video-tagging/            tags, buckets, library search
    └── video-review-os-plugins/  writing your own provider
```

## Prerequisites

```bash
pip install -e .              # from the repo root, or: pip install video-review-os
video-review-os init-config   # writes config.toml
```

ffmpeg and ffprobe must be on PATH. Python 3.11+.

## Install per harness

**Claude Code** — add the marketplace and install:

```bash
claude plugin marketplace add cgallic/video-review-os
claude plugin install video-review-os
```

Or point at a local checkout with `claude plugin marketplace add ./plugin`.

**Gemini CLI** — install the extension from the same directory:

```bash
gemini extensions install https://github.com/cgallic/video-review-os
# or, from a checkout:
gemini extensions link ./plugin
```

**Codex CLI** — skills load from the skills directory; the MCP server is a TOML entry:

```bash
mkdir -p ~/.codex/skills
cp -R plugin/skills/* ~/.codex/skills/
```

```toml
# ~/.codex/config.toml
[mcp_servers.video-review-os]
command = "python3"
args = ["/absolute/path/to/video-review-os/plugin/mcp/server.py"]
```

**Cursor / Copilot / anything else with MCP** — same server, standard stdio config:

```json
{
  "mcpServers": {
    "video-review-os": {
      "command": "python3",
      "args": ["/absolute/path/to/video-review-os/plugin/mcp/server.py"]
    }
  }
}
```

Copy `plugin/skills/*` into whatever directory your harness reads skills from.

## Configuration

Two environment variables, both optional:

| Variable | Effect |
| --- | --- |
| `VIDEO_REVIEW_CONFIG` | path to `config.toml` (defaults to built-in defaults) |
| `VIDEO_REVIEW_WORKSPACE` | directory the server resolves relative paths against (defaults to cwd) |

## Tools the server exposes

| Tool | Does |
| --- | --- |
| `vros_providers` | list every pluggable capability and the active implementation |
| `vros_scan` | list videos waiting in the watch folder |
| `vros_ingest` | create a project for one source video |
| `vros_review` | transcribe → clips → scenes → perceive → tag → captions → assemble |
| `vros_perceive` | visual attributes + subject-aware reframe window |
| `vros_tag` | write the tag record |
| `vros_read_artifact` | read any project artifact as JSON |
| `vros_render` | render assembly drafts locally (supports `dry_run`) |
| `vros_library_search` | find a spoken phrase across every project |
| `vros_dashboard` | rebuild the static review dashboard |

There is no publish tool and there will not be one. The pipeline ends at approved local
renders and manual queue files; anything past that is someone else's system.

## Verifying an install

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' \
  | python3 plugin/mcp/server.py
```

You should get a `serverInfo` block and a tool list. If the server exits complaining that
`video_review_os` is not importable, install the package (or run from the repo root,
where the server adds `src/` to the path itself).
