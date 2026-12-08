import hashlib
import json
import re
import tomllib
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from django.conf import settings

from .catalog import content_hash, version_matches


def project_families(project):
    from .models import ExtensionFamily

    families = ExtensionFamily.objects.filter(is_available=True)
    if project.restrict_extensions:
        families = families.filter(pk__in=project.allowed_extensions.values("pk"))
    return families


def mod_metadata(mods_path):
    mods, loaders, warnings = {}, set(), []
    if not mods_path:
        return mods, "unknown", True, warnings
    for path in sorted(Path(mods_path).glob("*.jar")):
        try:
            with ZipFile(path) as archive:
                names = set(archive.namelist())
                manifest = archive.read("META-INF/MANIFEST.MF").decode(errors="replace") if "META-INF/MANIFEST.MF" in names else ""
                jar_version = re.search(r"(?m)^Implementation-Version:\s*([^\r\n]+)", manifest)
                if "fabric.mod.json" in names:
                    data = json.loads(archive.read("fabric.mod.json"))
                    entries = [{"modId": data.get("id"), "version": data.get("version", "")}]
                    loaders.add("fabric")
                elif "quilt.mod.json" in names:
                    data = json.loads(archive.read("quilt.mod.json")).get("quilt_loader", {})
                    entries = [{"modId": data.get("id"), "version": data.get("version", "")}]
                    loaders.add("quilt")
                else:
                    metadata = next((name for name in ("META-INF/neoforge.mods.toml", "META-INF/mods.toml") if name in names), None)
                    if not metadata:
                        warnings.append(f"No supported mod metadata in {path.name}.")
                        continue
                    entries = tomllib.loads(archive.read(metadata).decode()).get("mods", [])
                    loaders.add("neoforge" if "neoforge" in metadata else "forge")
                for entry in entries:
                    identifier, version = entry.get("modId"), str(entry.get("version", ""))
                    if not identifier:
                        continue
                    if "${" in version:
                        version = jar_version.group(1).strip() if jar_version else ""
                    if identifier in mods and mods[identifier] != version:
                        version = ""  # Ambiguous versions cannot be treated as verified.
                        warnings.append(f"Multiple versions of mod {identifier} were found.")
                    mods[identifier] = version
        except (OSError, BadZipFile, ValueError, KeyError, AttributeError, UnicodeError):
            warnings.append(f"Could not read metadata from {path.name}.")
    return mods, next(iter(loaders)) if len(loaders) == 1 else "unknown", not warnings, warnings


def bluemap_version(command=None):
    # BlueMap embeds version.properties; inspecting it does not start Java/addons.
    path = Path(settings.BLUEMAP_CLI_PATH)
    if command and str(path).replace("\\", "/") not in [str(item).replace("\\", "/") for item in command]:
        return ""
    try:
        with ZipFile(path) as archive:
            if "de/bluecolored/bluemap/version.json" in archive.namelist():
                return str(json.loads(archive.read("de/bluecolored/bluemap/version.json")).get("version", ""))
            for name in archive.namelist():
                if name.endswith("version.properties") and "bluemap" in name.lower():
                    match = re.search(r"(?m)^(?:version|bluemap-version)\s*[=:]\s*(\d+(?:\.\d+)+)", archive.read(name).decode())
                    if match:
                        return match.group(1)
    except (OSError, BadZipFile, UnicodeError, ValueError):
        pass
    return ""


def environment(render, command=None):
    from renders.services import resolve_render_resources

    mods_path, minecraft_version = resolve_render_resources(render)
    mods, loader, complete, warnings = mod_metadata(mods_path)
    source = render.resource_source if render.resource_mode == "source" else render.world_folder.default_resource_source
    if source is None and render.world_folder.minecraft_server_id:
        source = render.world_folder.minecraft_server.resource_source
    if source and source.mod_loader != "unknown" and render.resource_mode != "custom":
        loader = source.mod_loader
    executable = Path(settings.BLUEMAP_CLI_PATH)
    identifiable = command is None or str(executable).replace("\\", "/") in [str(item).replace("\\", "/") for item in command]
    return {"minecraft": minecraft_version or "", "bluemap": bluemap_version(command),
            "loader": loader, "mods": mods, "metadata_complete": complete,
            "mods_path": mods_path.as_posix() if mods_path else "", "warnings": warnings,
            "runtime_path": executable.resolve().as_posix() if identifiable and executable.is_file() else "",
            "runtime_sha256": content_hash(executable) if identifiable and executable.is_file() else ""}


def fingerprint(releases):
    if not releases:
        return ""
    value = [{"id": item["id"], "artifacts": item["artifacts"]} for item in releases]
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def selection_plan(render, *, command=None, excluded_ids=None):
    selections = list(render.atlas.extension_selections.select_related("release", "family"))
    excluded = set(render.disabled_extensions.values_list("pk", flat=True)) if excluded_ids is None else set(excluded_ids)
    selected = [item for item in selections if item.family_id not in excluded]
    releases = [{"id": item.release_id, "family_id": item.family_id, "family": item.family.slug,
                 "name": item.family.name, "version": item.release.version,
                 "artifacts": item.release.artifacts, "compatibility": item.release.compatibility,
                 "dependencies": item.release.dependencies, "conflicts": item.release.conflicts,
                 "tested_combinations": item.release.tested_combinations} for item in selected]
    env = environment(render, command) if releases else {}
    errors, warnings = [], list(env.get("warnings", []))
    allowed = set(project_families(render.project).values_list("pk", flat=True))
    available = {item.family.slug: item.release.version for item in selected}
    addon_ids = set()
    for item, release in zip(selected, releases):
        label = f"{release['name']} {release['version']}"
        if item.family_id not in allowed or not item.release.is_available:
            errors.append(f"{label} is unavailable for this Project. Remove it from the Atlas or disable it for this Render.")
        for artifact in release["artifacts"]:
            addon_id = artifact.get("addon_id")
            if addon_id and addon_id in addon_ids:
                errors.append(f"Duplicate native addon id {addon_id}; select only one provider.")
            addon_ids.add(addon_id)
        requirements = release["compatibility"]
        for key in ("minecraft", "bluemap"):
            if key not in requirements:
                continue
            actual = env[key]
            matches = version_matches(actual, requirements[key]) if actual else None
            if matches is False:
                errors.append(f"{label} requires {key} {requirements[key]}; this Render uses {actual}.")
            elif matches is None:
                warnings.append(f"{label}: {key} compatibility is not verified (requires {requirements[key]}).")
        if requirements.get("loaders"):
            if env["loader"] == "unknown":
                warnings.append(f"{label}: loader compatibility is not verified.")
            elif env["loader"] not in requirements["loaders"]:
                errors.append(f"{label} requires loader {', '.join(requirements['loaders'])}; this Render uses {env['loader']}.")
        for identifier, rule in requirements.get("mods", {}).items():
            actual = env["mods"].get(identifier)
            if identifier not in env["mods"]:
                if env["metadata_complete"]:
                    errors.append(f"{label} requires mod resources for {identifier}, which were not found.")
                else:
                    warnings.append(f"{label}: could not verify whether {identifier} resources are present.")
            else:
                matches = version_matches(actual, rule) if actual else None
                if matches is False:
                    errors.append(f"{label} requires {identifier} {rule}; found {actual}.")
                elif matches is None:
                    warnings.append(f"{label}: {identifier} version compatibility is not verified (requires {rule}).")
        for dependency, rule in release["dependencies"].items():
            if dependency not in available:
                errors.append(f"{label} requires extension {dependency} {rule}. Enable a compatible release on the Atlas and this Render.")
            else:
                matches = version_matches(available[dependency], rule)
                if matches is False:
                    errors.append(f"{label} requires extension {dependency} {rule}; selected {available[dependency]}.")
                elif matches is None:
                    warnings.append(f"{label}: dependency {dependency} version compatibility is not verified.")
        for conflict in release["conflicts"]:
            if conflict in available:
                errors.append(f"{label} conflicts with extension {conflict}.")
    return {"releases": releases, "environment": env, "errors": errors, "warnings": warnings,
            "fingerprint": fingerprint(releases)}


def suggested_families(atlas):
    from projects.models import Render

    env = environment(Render(atlas=atlas))
    ids = set(env["mods"])
    return [family for family in project_families(atlas.project).prefetch_related("releases")
            if any(ids.intersection(release.compatibility.get("mods", {})) for release in family.releases.filter(is_available=True))]

