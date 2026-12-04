"""Run odoo-graph via `python3 -m odoo_agent_kit.graph`."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
