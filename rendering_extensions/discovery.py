"""Discover installed files under the configured extension root without executing them."""

from pathlib import Path
from zipfile import BadZipFile

from django.conf import settings

from .catalog import ExtensionError, inspect_artifact


def scan_extension_files():
    root = Path(settings.BLUEMAP_EXTENSIONS_DIR)
    files, issues = [], []

    def visit(directory):
        try:
            children = sorted(directory.iterdir(), key=lambda path: path.name.casefold())
        except OSError:
            issues.append(f"Cannot read extension folder: {directory.relative_to(root).as_posix()}.")
            return
        for path in children:
            relative = path.relative_to(root).as_posix()
            if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
                issues.append(f"Skipped filesystem link: {relative}.")
                continue
            try:
                is_pack = path.is_dir() and ((path / "pack.mcmeta").is_file() or (path / "assets").is_dir() or (path / "bluemap.addon.json").exists())
                if is_pack or (path.is_file() and path.suffix.lower() in {".jar", ".zip"}):
                    info = inspect_artifact(relative)
                    files.append({**info, "path": relative, "name": path.name,
                                  "folder": "" if path.parent == root else path.parent.relative_to(root).as_posix(),
                                  "kind_label": "Native addon" if info["kind"] == "addon" else "Resource pack"})
                elif path.is_dir():
                    visit(path)
            except ExtensionError as exc:
                issues.append(f"{relative}: {exc}")
            except (OSError, BadZipFile):
                issues.append(f"Cannot read extension file or folder: {relative}.")

    if not root.exists():
        issues.append("The extension directory does not exist yet. Install files in the configured extension folder, then scan again.")
    elif not root.is_dir():
        issues.append("The configured extension location is not a directory.")
    else:
        visit(root)
    files.sort(key=lambda item: (item["folder"].casefold(), item["kind"] != "addon", item["name"].casefold()))
    return {"root": root, "files": files, "issues": issues}
