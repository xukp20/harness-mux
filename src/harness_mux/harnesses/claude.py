from pathlib import Path
import re

from .base import Adapter, home_path


def native_version(path: Path) -> str | None:
    resolved = path.resolve()
    if resolved.parent.name == "versions" and re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][\w.-]+)?", resolved.name):
        return resolved.name
    return None


adapter = Adapter("claude", "claude", lambda: home_path("CLAUDE_CONFIG_DIR", ".claude"),
                  packages=("@anthropic-ai/claude-code",), native_version=native_version)
