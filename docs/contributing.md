# Contributing and Project Layout

Contributor workflow, platform support, security considerations, and the repository layout.

## Contributing

We welcome contributions! The following areas especially need help:

### Help Wanted: Untested API Methods

**5 methods** (1.5%) remain untested against a live DaVinci Resolve instance. If you have access to the required infrastructure or content, we'd love a PR with test confirmation:

1. **Cloud Project Methods** (4 methods) — Need DaVinci Resolve cloud infrastructure:
   - `ProjectManager.CreateCloudProject`
   - `ProjectManager.LoadCloudProject`
   - `ProjectManager.ImportCloudProject`
   - `ProjectManager.RestoreCloudProject`

2. **HDR Analysis** (1 method) — Needs specific content:
   - `Timeline.AnalyzeDolbyVision` — needs HDR/Dolby Vision content

### How to Contribute

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/my-contribution`)
3. Run the existing test suite to ensure nothing breaks
4. Add your test results or fixes
5. Submit a pull request

### Other Contribution Ideas

- **Windows testing** — All tests were run on macOS; Windows verification welcome
- **Linux testing** — DaVinci Resolve supports Linux; test coverage needed
- **Resolve version compatibility** — Test against Resolve 18.x, 19.0, or newer versions
- **Bug reports** — If a tool returns unexpected results on your setup, file an issue
- **Documentation** — Improve examples, add tutorials, translate docs

### Adding or changing an action

A compound tool takes `(action, params)`. An action is named in several places,
and guards in `tests/` fail when they disagree:

- **Most tools** dispatch with an `if action == "x"` chain. A new action needs
  its branch, its name in the list the tool passes to `_unknown(...)`, and its
  line in the tool's docstring.
- **`project_manager_folders` and `gallery`** are table-driven
  (`src/utils/action_registry.py`): one `Action(...)` entry gives the handler, the
  parameters and what it returns, and the dispatch, the valid-action list and the
  description are built from it. The table must be a literal, because the safety
  guards read it from source.
- **Either way**, run `python scripts/gen_tool_action_index.py` afterwards. It
  regenerates `src/utils/tool_action_index.py`, which is what the server
  advertises in each tool's schema.
- **A write** also needs `@_destructive_op` on its tool, an entry in the
  destructive-action registry, and a risk rule; `tests/test_write_enforcement_ratchet.py`
  explains why and fails without them.

`python scripts/measure_tool_surface.py` shows what the result costs a client:
the size of each tool's entry in `tools/list`.

## Platform Support

| Platform | Status | Resolve Paths Auto-Detected | Notes |
|----------|--------|----------------------------|-------|
| macOS | ✅ Tested | `/Library/Application Support/Blackmagic Design/...` | Primary development and test platform |
| Windows | ✅ Supported | `C:\ProgramData\Blackmagic Design\...` | Community-tested; installer now emits env + `PYTHONHOME` for Resolve 20.3 multi-Python setups |
| Linux | ⚠️ Experimental | `/opt/resolve/...` | Should work — testing and feedback welcome |

## Security Considerations

This MCP server controls DaVinci Resolve via its Scripting API. Some tools perform actions that are destructive or interact with the host filesystem:

| Tool | Risk | Mitigation |
|------|------|------------|
| `quit_app` / `restart_app` | Terminates the Resolve process. Both save the open project first and refuse when that fails or a render is running; `quit_app(save_project=False)` and `force=True` lose unsaved changes | MCP clients should require explicit user confirmation before calling these tools. Subprocess calls use hardcoded command lists (no shell injection possible). |
| `export_layout_preset` / `import_layout_preset` / `delete_layout_preset` | Read/write/delete files in the Resolve layout presets directory | Path traversal protection validates all resolved paths stay within the expected presets directory (v2.0.7+). |
| `save_project` | Creates and removes a temporary `.drp` file in the system temp directory | Path is constructed server-side with no LLM-controlled input. |

**Recommendations for MCP client developers:**
- Enable tool-call confirmation prompts for destructive tools (`quit_app`, `restart_app`, `delete_layout_preset`)
- Do not grant blanket auto-approval to all tools in this server

## Project Structure

```
davinci-resolve-mcp/
├── install.py                    # Universal installer (macOS/Windows/Linux)
├── src/
│   ├── server.py                # Compound MCP server — 37 tools (default);
│   │                            # --full: granular entrypoint — 390 tools
│   ├── resolve_mcp_server.py    # Retired launcher: exits, names `server.py --full`
│   ├── granular/                # Modular full-server implementation
│   └── utils/                   # Platform detection, Resolve connection helpers
├── tests/                       # offline suite (test_*.py) + live harnesses (live_*.py):
│                                # 5-phase live API suite + Resolve 20/21 deltas
├── docs/
│   ├── README.md                 # Documentation index
│   ├── SKILL.md                  # AI assistant operating reference
│   ├── guides/                   # Media analysis and decision guides
│   ├── process/                  # Release and maintenance process docs
│   ├── reference/                # Resolve scripting API reference
│   ├── kernels/                  # Maintained workflow support maps
│   ├── authoring/                # Fuse/DCTL and script authoring references
│   ├── integrations/             # Resolve-hosted integration references
│   └── notes/                    # Resolve developer-package notes
└── examples/                    # MCP prompt recipes for markers, media, and timeline workflows
```
