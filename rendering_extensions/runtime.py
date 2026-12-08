"""Prepare one Render's immutable selection without touching source mods or other Renders."""

import json
import shutil
from pathlib import Path

from django.conf import settings

from .catalog import ExtensionError, content_hash, verify_artifact
from .compatibility import selection_plan


def managed_render(render):
    return render.extension_runtime_enabled or render.atlas.extension_selections.exists()


def config_directory(render, *, markers=False):
    return settings.BLUEMAP_CONFIG_DIR / "renders" / str(render.pk) / ("markers" if markers else "terrain")


def viewer_directory(render):
    return settings.BLUEMAP_WEBROOT_DIR / "viewers" / str(render.pk)


def has_terrain(render):
    from renders.services import bluemap_output_map_ids

    for map_id in bluemap_output_map_ids(render):
        directory = settings.BLUEMAP_WEBROOT_DIR / "maps" / map_id
        if directory.is_dir() and any(path.is_file() and path.name not in {"markers.json", "markers.json.gz", "settings.json"}
                                      for path in directory.rglob("*")):
            return True
    return False


def rebuild_required(render, plan):
    return has_terrain(render) and render.terrain_extension_fingerprint != plan["fingerprint"]


def validate_execution(render_config, plan, operation):
    errors = list(plan["errors"])
    render = render_config.render
    if managed_render(render):
        template = render_config.profile.marker_command_template if operation == "markers" else render_config.profile.command_template
        if "{config_dir}" not in template:
            errors.append("This BlueMap Profile must use {config_dir} to load the Render's isolated extension configuration.")
        if not render.extension_runtime_enabled:
            packs = settings.BLUEMAP_CONFIG_DIR / "packs"
            if packs.exists() and any(packs.iterdir()):
                errors.append("Global BlueMap packs are installed. Register and select their approved replacements before moving this Render to managed extensions; the global packs folder must be empty during migration.")
    if operation == "update" and rebuild_required(render, plan):
        errors.append("The effective rendering extensions changed. Use Rebuild Render to regenerate existing models and textures.")
    if errors:
        raise ExtensionError(errors)
    # Verify before any runtime/output writes. Source code and hashes were approved at registration.
    for release in plan["releases"]:
        for artifact in release["artifacts"]:
            verify_artifact(artifact)


def prepare_runtime(render, plan, directory):
    """Materialize approved copies, never mount the world's mods as executable packs."""
    directory = Path(directory)
    allowed = {config_directory(render).resolve(), config_directory(render, markers=True).resolve()}
    if directory.resolve() not in allowed or directory.is_symlink():
        raise ExtensionError("Invalid managed Render directory.")
    environment = plan.get("environment", {})
    if environment.get("runtime_sha256"):
        runtime = Path(environment["runtime_path"])
        if not runtime.is_file() or content_hash(runtime) != environment["runtime_sha256"]:
            raise ExtensionError("This job's BlueMap executable changed. Restore it before resuming; no runtime substitution is allowed.")
    sources = [(release, artifact, verify_artifact(artifact))
               for release in plan["releases"] for artifact in release["artifacts"]]
    # Copies prevent a catalog file replacement from changing an already running process.
    staged = directory / "packs.next"
    if staged.exists():
        if staged.is_symlink():
            raise ExtensionError("The managed packs staging directory cannot be a link.")
        shutil.rmtree(staged)
    staged.mkdir(parents=True)
    try:
        for index, (release, artifact, source) in enumerate(sorted(sources, key=lambda item: (item[1]["order"], item[0]["family"], item[1]["path"]))):
            suffix = ".jar" if artifact["kind"] == "addon" else (".zip" if source.is_file() else "")
            destination = staged / f"{index:04d}_{release['family']}{suffix}"
            if source.is_dir():
                shutil.copytree(source, destination)
            else:
                shutil.copyfile(source, destination)
            if content_hash(destination) != artifact["sha256"]:
                raise ExtensionError("An extension artifact changed while its runtime was being prepared.")
        packs = directory / "packs"
        if packs.is_symlink():
            raise ExtensionError("The managed packs directory cannot be a link.")
        if packs.exists():
            shutil.rmtree(packs)
        staged.rename(packs)
        core = directory / "core.conf"
        if not core.exists():
            master = settings.BLUEMAP_CONFIG_DIR / "core.conf"
            if master.is_file():
                shutil.copyfile(master, core)
        # Only this Render's generated map belongs in this execution environment.
        maps = directory / "maps"
        maps.mkdir(exist_ok=True)
        for existing in maps.glob("*.conf"):
            if existing.name != f"{render.bluemap_map_id}.conf":
                existing.unlink()
    finally:
        if staged.exists():
            shutil.rmtree(staged)


def extension_status(render):
    plan = selection_plan(render)
    return {**plan, "rebuild_required": rebuild_required(render, plan)}

