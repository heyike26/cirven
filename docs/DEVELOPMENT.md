# Development

## Repository layout

| Path | Responsibility |
| --- | --- |
| `apps/agent-shell` | SolidJS workbench, workflow views, and desktop renderer |
| `apps/api` | FastAPI service, HTTP routes, and command-line entry point |
| `apps/desktop-host` | Electron host, desktop surfaces, and local bridges |
| `packages/dynamic_workflow` | Stage context, approvals, coverage, evidence, and bench coordination |
| `packages/agent_sessions` | Projects, conversations, and agent-session services |
| `packages/ui_audit` | Window and browser UI inventory, observations, and reports |
| `plugins/vscode-companion` | VS Code companion |
| `contracts` and `tests` | Protocol contracts and regression tests |

## Local development

Follow [Build from source](../README.md#build-from-source) to prepare the pinned upstream sources and build the workbench. Set `EEAS_DATA_DIR` to a separate empty directory for development state. Set `EEAS_PORT` to choose a different localhost port. Configure model credentials in your local environment or through the app.

On Windows, create the environment with `py -3.10 -m venv .venv` and activate it with `.\.venv\Scripts\Activate.ps1`. Use the same dependency setup and frontend commands.

## Run focused tests

From the repository root, install the development requirements and prepare the pinned build inputs.

```bash
python -m pip install -r requirements-dev.txt
python scripts/prepare_source_checkout.py
python -m pytest -q tests/test_workflow_kernel_http.py tests/test_workflow_station.py tests/test_workflow_station_worker.py tests/test_verify_workflow_delivery.py
npm --prefix apps/agent-shell run typecheck
```

For browser cases, install Chromium with `python -m playwright install chromium`. Some cases require a configured native runtime, an external service, or Windows. Public release notes record the scope verified for each Windows package.
