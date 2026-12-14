"""The saved account key: PIRATEFACE_KEY or the saved key file. Read-only, never prompts.

Shared by the seeding side (which prompts for the key) and the API side (which reads it to
authenticate). Lives below both to keep neither importing the other."""

import os
from pathlib import Path

CONFIG = os.environ.get("APPDATA") if os.name == "nt" else os.environ.get("XDG_CONFIG_HOME")
KEY_FILE = Path(CONFIG or Path.home() / ".config") / "pirateface" / "key"


def read_key():
    """The saved account key, or None. Never prompts."""
    try:
        key = os.environ.get("PIRATEFACE_KEY") or (KEY_FILE.read_text().strip() if KEY_FILE.exists() else "")
    except OSError:
        return None
    return key or None
