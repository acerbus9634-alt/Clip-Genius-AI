"""Package the ClipGenius MVP into a ready-to-download ZIP.

Usage:  python make_zip.py [output.zip]
Excludes: node_modules, .venv, caches, DBs, generated media, whisper models.
"""
import pathlib
import sys
import zipfile

ROOT = pathlib.Path(__file__).parent.resolve()

EXCLUDE_DIRS = {
    "node_modules", ".venv", "venv", "__pycache__", ".git", ".pytest_cache",
    ".mypy_cache", ".vite", "dist", "build", "whisper_models", ".idea", ".vscode",
    "ClipGenius-AI-MVP",  # extracted copy of the zip itself (nested duplicate)
    "github_upload",  # staging folder for GitHub drag-drop uploads
}
# generated/runtime data — ships clean, regenerates on first run
EXCLUDE_FILES = {
    "clipgenius.db", "clipgenius.db-wal", "clipgenius.db-shm",
    ".env",  # never let a real API key into the package
}
EXCLUDE_FILE_PATTERNS = (".pyc", ".log", ".tmp")
# media dirs: keep structure, drop contents
MEDIA_DIRS = {"uploads", "clips", "exports", "thumbs"}
MEDIA_KEEP_EXT = {".gitkeep"}


def keep(path: pathlib.Path) -> bool:
    rel = path.relative_to(ROOT)
    parts = rel.parts
    # excluded directories anywhere in the path
    if any(p in EXCLUDE_DIRS for p in parts):
        return False
    name = path.name
    if name in EXCLUDE_FILES:
        return False
    if name.endswith(EXCLUDE_FILE_PATTERNS):
        return False
    # media folders: only ship placeholder markers
    if parts and parts[0] in MEDIA_DIRS:
        if path.is_file() and path.suffix in MEDIA_KEEP_EXT:
            return True
        return False
    return True


def main() -> int:
    out = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "ClipGenius-AI-MVP.zip"
    if out.exists():
        out.unlink()
    files = [p for p in ROOT.rglob("*") if p.is_file() and keep(p)]
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in sorted(files):
            z.write(p, p.relative_to(ROOT))
    # report
    size = out.stat().st_size
    print(f"Created {out.name} ({size / 1e6:.1f} MB, {len(files)} files)")
    for f in sorted(files)[:400]:
        print("  +", f.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
