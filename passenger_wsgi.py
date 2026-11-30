"""Entry point for cPanel "Setup Python App" (Passenger).

Settings are loaded from .env by app/config.py. Do not paste secrets into
cPanel's environment-variable UI (CLAUDE.md §5.1).
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.dashboard import create_app  # noqa: E402

application = create_app()
