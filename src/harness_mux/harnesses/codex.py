from pathlib import Path

from .base import Adapter, CODEX_SKILLS, home_path, read_metadata


def native_version(path: Path) -> str | None:
    return read_metadata(path.resolve().parent.parent / "codex-package.json").get("version")


adapter = Adapter("codex", "codex", lambda: home_path("CODEX_HOME", ".codex"), CODEX_SKILLS,
                  ("@openai/codex", "@openai/codex-linux-x64", "@openai/codex-linux-arm64",
                   "@openai/codex-darwin-arm64", "@openai/codex-darwin-x64",
                   "@openai/codex-win32-x64", "@openai/codex-win32-arm64"), native_version)
