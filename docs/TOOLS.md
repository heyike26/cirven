# Tools and dependencies

| Tool | Role in Cirven |
| --- | --- |
| [Python](https://www.python.org/) and [FastAPI](https://fastapi.tiangolo.com/) | Local API, workflow execution, and evidence verification. See `requirements-source.txt`. |
| [Node.js](https://nodejs.org/), [Vite](https://vite.dev/), and [SolidJS](https://docs.solidjs.com/) | Workbench build. See `apps/agent-shell/package-lock.json`. |
| [Electron](https://www.electronjs.org/) and [VS Code](https://code.visualstudio.com/api) | Windows desktop host and optional editor companion. |
| [OpenCode](https://opencode.ai/docs/) and [Claude Code](https://code.claude.com/docs/) | Configurable execution runtimes. The repository includes Cirven's OpenCode integration code under `toolchain/opencode-plugins`. |
| [Model Context Protocol](https://modelcontextprotocol.io/) | Per-stage connectors and tools. The deliverable authoring skill is under `plugins/deliverable-authoring`. |
| [pytest](https://docs.pytest.org/) and [Playwright](https://playwright.dev/python/) | Workflow contracts, API checks, and browser interaction tests. |
| [Ghostty Web](https://github.com/coder/ghostty-web), [ELK](https://github.com/kieler/elkjs), [Marked](https://github.com/markedjs/marked), and [Zod](https://zod.dev/) | Terminal, graph layout, Markdown, and schema validation. `scripts/prepare_source_checkout.py` prepares pinned build inputs. |

The pinned OpenCode source is recorded in `toolchain/source-inputs/opencode.json`. Frontend dependency notices live in `apps/agent-shell/public/licenses`. [Third-party notices](../NOTICE.md) · [Development skills](../toolchain/dev-skills)
