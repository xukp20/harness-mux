from pathlib import Path

from .base import Adapter, home_path, is_link, read_metadata


ASYNC_PACKAGE = "npm:pi-async@0.5.4"
ASYNC_EXTENSIONS = ("pi-async", "pi-background-bash")


def diagnostics(home: Path, _bus: Path) -> dict:
    settings = read_metadata(home / "settings.json")
    packages = settings.get("packages") or []
    sources = [value.get("source") if isinstance(value, dict) else value for value in packages]
    rows = []
    for name in ASYNC_EXTENSIONS:
        source = next((s for s in sources if isinstance(s, str) and
                       (s == f"npm:{name}" or s.startswith(f"npm:{name}@"))), None)
        manifests = (home / "npm/node_modules" / name / "package.json",
                     home / "extensions" / name / "package.json")
        manifest = next((path for path in manifests if path.is_file()), None)
        local = sorted((home / "extensions").glob(f"{name}.*"))
        version = read_metadata(manifest).get("version") if manifest else None
        if version is None and source and "@" in source:
            version = source.split("@", 1)[1]
        rows.append({"name": name, "installed": bool(manifest or local), "configured": source is not None,
                     "version": version, "path": str(manifest.parent if manifest else local[0]) if manifest or local else None})
    return {"asyncExtensions": rows, "recommendedAsyncExtension": ASYNC_PACKAGE}


def setup_plan(home: Path, _bus: Path, with_async: bool) -> dict:
    if not with_async:
        return {}
    settings, npm = home / "settings.json", home / "npm"
    conflicts = [str(path) for path, valid in ((settings, settings.is_file()), (npm, npm.is_dir()))
                 if is_link(path) or (path.exists() and not valid)]
    return {
        "conflicts": conflicts,
        "command": {
            "argv": ["pi", "install", ASYNC_PACKAGE],
            "env": {"PI_CODING_AGENT_DIR": str(home), "npm_config_ignore_scripts": "true"},
            "cacheInBackup": "npm-cache",
            "paths": [str(settings), str(npm)],
        },
    }


adapter = Adapter("pi", "pi", lambda: home_path("PI_CODING_AGENT_DIR", ".pi", "agent"),
                  packages=("@earendil-works/pi-coding-agent", "@mariozechner/pi-coding-agent"),
                  diagnostics=diagnostics, setup_plan=setup_plan, supports_async_install=True)
