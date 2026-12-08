"""Read approved local artifacts as data; never execute files to inspect them."""

import hashlib
import json
import re
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from django.conf import settings
from django.core.exceptions import ValidationError


class ExtensionError(ValidationError):
    def __str__(self):
        return " ".join(self.messages)


def validate_version_rule(rule):
    if not isinstance(rule, str):
        raise ExtensionError("Version requirements must be strings, e.g. >=5.22,<5.24 or ==1.20.1.")
    if rule in ("", "*"):
        return
    for part in rule.split(","):
        if not re.fullmatch(r"\s*(?:==|!=|>=|<=|>|<)\d+(?:\.\d+)*(?:\.\*)?\s*", part):
            raise ExtensionError(f"Invalid version requirement: {rule}. Use numeric comparisons separated by commas.")
        if "*" in part and not part.strip().startswith(("==", "!=")):
            raise ExtensionError("Wildcard requirements support only == and !=.")


def version_matches(version, rule):
    """Return None for unconventional versions, never guess from filenames."""
    if rule in ("", "*"):
        return True
    if not version or not re.fullmatch(r"\d+(?:\.\d+)*", version):
        return None
    actual = tuple(map(int, version.split(".")))
    for part in rule.split(","):
        match = re.fullmatch(r"\s*(==|!=|>=|<=|>|<)([\d.]+)(\*)?\s*", part)
        if not match:
            return None
        operator, target, wildcard = match.groups()
        expected = tuple(map(int, target.rstrip(".").split(".")))
        if wildcard:
            equal = actual[:len(expected)] == expected
            good = equal if operator == "==" else not equal
        else:
            length = max(len(actual), len(expected))
            left = actual + (0,) * (length - len(actual))
            right = expected + (0,) * (length - len(expected))
            good = {"==": left == right, "!=": left != right, ">=": left >= right,
                    "<=": left <= right, ">": left > right, "<": left < right}[operator]
        if not good:
            return False
    return True


def validate_requirements(compatibility, dependencies, conflicts):
    if not isinstance(compatibility, dict) or set(compatibility) - {"bluemap", "minecraft", "loaders", "mods"}:
        raise ExtensionError("Compatibility supports bluemap, minecraft, loaders, and mods.")
    for name in ("bluemap", "minecraft"):
        if name in compatibility:
            validate_version_rule(compatibility[name])
    loaders = compatibility.get("loaders", [])
    if not isinstance(loaders, list) or any(not isinstance(item, str) or item not in {"forge", "neoforge", "fabric", "quilt"} for item in loaders):
        raise ExtensionError("Loaders must be a list containing forge, neoforge, fabric, or quilt.")
    for mapping in (compatibility.get("mods", {}), dependencies):
        if not isinstance(mapping, dict):
            raise ExtensionError("Mods and dependencies must be objects mapping identifiers to version requirements.")
        for name, rule in mapping.items():
            if not re.fullmatch(r"[a-z0-9_-]+", name):
                raise ExtensionError(f"Invalid identifier: {name}.")
            validate_version_rule(rule)
    if not isinstance(conflicts, list) or any(not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_-]+", name) for name in conflicts):
        raise ExtensionError("Conflicts must be a list of extension identifiers.")


def artifact_path(relative):
    root = Path(settings.BLUEMAP_EXTENSIONS_DIR).resolve()
    if not isinstance(relative, str):
        raise ExtensionError("Artifact paths must be strings relative to the extension catalog directory.")
    path = root / str(relative)
    if not relative or Path(relative).is_absolute() or ".." in Path(relative).parts:
        raise ExtensionError("Artifact paths must be relative to the extension catalog directory.")
    # Reject links in every component, including links resolving inside the root.
    current = root
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink() or (hasattr(current, "is_junction") and current.is_junction()):
            raise ExtensionError("Catalog artifacts must not use filesystem links.")
    resolved = path.resolve()
    if not resolved.is_relative_to(root) or resolved == root or not resolved.exists():
        raise ExtensionError(f"Catalog artifact is missing or outside the catalog: {relative}.")
    return resolved


def content_hash(path):
    digest = hashlib.sha256()
    if path.is_dir():
        for child in sorted(path.rglob("*")):
            if child.is_symlink() or (hasattr(child, "is_junction") and child.is_junction()):
                raise ExtensionError("Resource folders must not contain filesystem links.")
            if child.is_file():
                name = child.relative_to(path).as_posix().encode()
                digest.update(len(name).to_bytes(8, "big"))
                digest.update(name)
                digest.update(bytes.fromhex(content_hash(child)))
    else:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def inspect_artifact(relative):
    """Identify a file by its contents; discovery does not approve it or hash it."""
    path = artifact_path(relative)
    info = {"kind": "resource", "addon_id": "", "version": ""}
    try:
        if path.is_dir():
            if (path / "bluemap.addon.json").exists():
                raise ExtensionError("Native addons must be JAR files; resource folders cannot contain addon entrypoints.")
        else:
            if path.suffix.lower() not in {".jar", ".zip"}:
                raise ExtensionError("Artifacts must be JAR/ZIP archives or resource folders.")
            with ZipFile(path) as archive:
                if "bluemap.addon.json" in archive.namelist():
                    if path.suffix.lower() != ".jar":
                        raise ExtensionError("Native addon JARs require bluemap.addon.json and a .jar filename.")
                    descriptor = json.loads(archive.read("bluemap.addon.json"))
                    if not isinstance(descriptor, dict):
                        raise ExtensionError("The native addon descriptor must be a JSON object.")
                    if not isinstance(descriptor.get("id"), str) or not descriptor["id"]:
                        raise ExtensionError("The native addon descriptor requires an id.")
                    if not isinstance(descriptor.get("entrypoint"), str) or not descriptor["entrypoint"]:
                        raise ExtensionError("The native addon descriptor requires an entrypoint.")
                    version = descriptor.get("version", "")
                    info.update(kind="addon", addon_id=descriptor["id"],
                                version=version if isinstance(version, str) and "${" not in version else "")
    except (BadZipFile, ValueError, KeyError, UnicodeError) as exc:
        raise ExtensionError(f"Invalid artifact archive: {relative}.") from exc
    return info


def seal_artifacts(artifacts):
    if not isinstance(artifacts, list) or not artifacts:
        raise ExtensionError("A release requires at least one artifact.")
    result = []
    addon_ids = set()
    for index, artifact in enumerate(artifacts):
        if not isinstance(artifact, dict) or set(artifact) - {"path", "kind", "sha256", "order", "addon_id"}:
            raise ExtensionError("Each artifact needs path and kind (addon or resource); order is optional.")
        kind = artifact.get("kind")
        if kind not in {"addon", "resource"}:
            raise ExtensionError("Artifact kind must be addon or resource.")
        path = artifact_path(artifact.get("path", ""))
        info = inspect_artifact(artifact["path"])
        if kind == "resource" and info["kind"] == "addon":
            raise ExtensionError("An executable BlueMap addon cannot be registered as a resource pack.")
        if kind == "addon" and info["kind"] != "addon":
            raise ExtensionError("Native addon JARs require bluemap.addon.json.")
        addon_id = info["addon_id"]
        if addon_id and addon_id in addon_ids:
            raise ExtensionError(f"Duplicate native addon id: {addon_id}.")
        if addon_id:
            addon_ids.add(addon_id)
        order = artifact.get("order", index)
        if type(order) is not int or not 0 <= order <= 9999:
            raise ExtensionError("Artifact order must be an integer from 0 to 9999.")
        digest = content_hash(path)
        if artifact.get("sha256") and artifact["sha256"] != digest:
            raise ExtensionError(f"Artifact checksum does not match the supplied SHA-256: {artifact['path']}.")
        result.append({"path": path.relative_to(Path(settings.BLUEMAP_EXTENSIONS_DIR).resolve()).as_posix(),
                       "kind": kind, "sha256": digest, "order": order, "addon_id": addon_id})
    return sorted(result, key=lambda item: (item["order"], item["path"]))


def verify_artifact(artifact):
    path = artifact_path(artifact["path"])
    if content_hash(path) != artifact["sha256"]:
        raise ExtensionError(f"Approved artifact changed: {artifact['path']}. Restore it or register a new release.")
    return path

