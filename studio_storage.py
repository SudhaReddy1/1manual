"""Save / resume storage for the Seed Manual Studio (standalone).
One JSON file per project, rolling backups in _backups, and automatic fallback
to the newest backup if the main file is unreadable.
"""
import json
import os
import re
import shutil
import time
from pathlib import Path

_SETTINGS_FILE = Path.home() / ".seed_manual_studio.json"
KEEP_BACKUPS = 10


def _default_dir() -> Path:
    home = Path.home()
    for base in (home / "OneDrive" / "Documents", home / "Documents"):
        if base.exists():
            return base / "SeedManualProjects"
    return home / "SeedManualProjects"


def projects_dir() -> Path:
    env = os.getenv("SEED_PROJECTS_DIR", "").strip()          # mainly for testing
    custom = env
    if not custom:
        try:
            custom = json.loads(_SETTINGS_FILE.read_text(encoding="utf-8")).get("projects_dir", "")
        except Exception:
            custom = ""
    d = Path(custom).expanduser() if custom else _default_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def set_projects_dir(path: str) -> None:
    p = Path(path.strip()).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    probe = p / ".write_test"
    probe.write_text("ok")
    probe.unlink()
    _SETTINGS_FILE.write_text(json.dumps({"projects_dir": str(p)}), encoding="utf-8")


def safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9 _.-]+", "", name or "").strip().strip(".")
    return (cleaned or "my_manual")[:80]


def _file(name: str) -> Path:
    return projects_dir() / f"{safe_name(name)}.json"


def _backups(name: str) -> list[Path]:
    folder = projects_dir() / "_backups"
    if not folder.exists():
        return []
    return sorted(folder.glob(f"{safe_name(name)}__*.json"), reverse=True)


def list_projects() -> list[str]:
    return sorted(p.stem for p in projects_dir().glob("*.json") if not p.name.startswith("_"))


def save_project(name: str, data: dict) -> Path:
    target = _file(name)
    if target.exists():                                        # rolling backup of the previous version
        bdir = projects_dir() / "_backups"
        bdir.mkdir(exist_ok=True)
        shutil.copy2(target, bdir / f"{safe_name(name)}__{time.strftime('%Y%m%d-%H%M%S')}.json")
        for old in _backups(name)[KEEP_BACKUPS:]:
            old.unlink(missing_ok=True)
    tmp = target.with_suffix(".json.tmp")                      # write then rename: no half-written files
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(target)
    return target


def load_project(name: str) -> dict:
    """Return the saved project; if the main file is unreadable, the newest readable backup."""
    for candidate in [_file(name)] + _backups(name):
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if candidate != _file(name):
                    data["_recovered_from_backup"] = candidate.name
                return data
        except Exception:
            continue
    return {}


def import_projects_from_folder(folder: str) -> list[str]:
    src = Path(folder.strip().strip('"'))
    if not src.is_dir():
        raise FileNotFoundError(f"Folder not found: {src}")
    copied = []
    for f in src.glob("*.json"):
        if f.name.startswith("_") or (projects_dir() / f.name).exists():
            continue
        try:
            if isinstance(json.loads(f.read_text(encoding="utf-8")), dict):
                shutil.copy2(f, projects_dir() / f"{safe_name(f.stem)}.json")
                copied.append(f.stem)
        except Exception:
            continue
    return copied


def import_project_bytes(filename: str, raw: bytes) -> str:
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError
    except Exception:
        raise ValueError(f"'{filename}' is not a valid project file.")
    name = safe_name(Path(filename).stem)
    if _file(name).exists():
        name = f"{name}_imported"
    save_project(name, data)
    return name


def export_project_bytes(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")
