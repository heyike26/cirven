# Cirven

![Cirven. From requirements to delivery.](docs/screenshots/cirven-cover.png)

**A local-first Windows workbench for agent-assisted engineering.** Cirven keeps requirements, design decisions, implementation, and test evidence in one project. Review each step before work moves forward, and return from a delivered file to the requirement and test that support it.

[**Download for Windows**](https://github.com/heyike26/cirven/releases) · [Getting started](docs/GETTING_STARTED.md) · [Build from source](#build-from-source) · [简体中文](README.zh-CN.md)

## An engineering workflow you can review

**Plan.** Capture the project constraints, turn requests into verifiable requirements, compare implementation options, and define test cases.

**Build.** Turn approved decisions into a design and execution plan. Each stage can have its own conversation, inputs, and allowed tools. Add a note or annotate an output from the floating assistant.

**Verify and deliver.** Follow requirement coverage through test outcomes and delivery files. Unresolved checks stay visible, and delivered archives can be checked against their receipts.

![Cirven delivery stage showing an approved release package and its evidence](docs/screenshots/cirven-delivery.png)

*Cirven running the default workflow with synthetic project data.*

## Work where the project lives

| Feature | How it fits |
| --- | --- |
| Daily workspace | Keep conversations, files, and drafts together outside a formal workflow. |
| Floating assistant | Ask, review, or annotate while keeping the current workspace in view. |
| Runtime choice | Configure OpenCode or Claude Code and a compatible model connection for the work you run. |
| Local collaboration | Pair the optional VS Code companion with the desktop app. Use workflow stations to coordinate supported local bench tasks. |
| Backup and recovery | Back up private state through the desktop maintenance tool and restore it to a separate installation for the same Windows user. |

## Install

Download the **Windows x64 ZIP** and its checksum from [Releases](https://github.com/heyike26/cirven/releases). Extract the entire archive into a writable folder on **D:** or **E:**, then run `START_EEAS.cmd`. The ZIP includes Python 3.10 and Electron. Configure your model connection on first use.

The VS Code companion is a separate, optional `.vsix` asset. See the [installation and verification guide](docs/GETTING_STARTED.md) for details.

## Build from source

For the development web workbench on Linux or WSL, install Python 3.10 and Node.js 22.22.2 or later, then run the following from the repository root.

```bash
python3.10 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-source.txt
python scripts/prepare_source_checkout.py
npm --prefix apps/agent-shell ci
npm --prefix apps/agent-shell run build
python -m apps.api serve
```

Open `http://127.0.0.1:8765/agent-shell/`. The initial setup fetches pinned build inputs. [Development and tests](docs/DEVELOPMENT.md) · [Workflow verification](docs/WORKFLOW_VERIFICATION.md) · [Tooling](docs/TOOLS.md) · [Third-party notices](NOTICE.md)
