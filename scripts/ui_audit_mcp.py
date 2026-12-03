"""Launch the UI audit MCP server from a checkout or an isolated source install."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from packages.ui_audit.mcp_server import main

if __name__ == "__main__":
    main()
