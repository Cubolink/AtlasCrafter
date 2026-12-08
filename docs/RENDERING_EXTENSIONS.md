# Rendering extensions

[Back to README](../README.md) | [Requirements and design](RENDERING_EXTENSIONS_SPEC.md)

AtlasCrafter can load approved native BlueMap addons and resource packs alongside a world's Minecraft mod resources. Extensions improve static renders of saved worlds. They do not run the Minecraft server or provide live moving objects.

## Configure availability and selection

| Level | Action | Permission |
| :--- | :--- | :--- |
| Panel Settings -> Rendering Extensions | Register families and installed releases; change availability | Superadministrator |
| Manage Projects -> Edit Project | Use the server catalog, or restrict available extension families | Superadministrator |
| Atlas -> Rendering Extensions | Enable families and choose their exact installed releases | Project Administrator or Superadministrator |
| Edit Render -> Rendering Extensions | Disable some inherited extensions | Project Administrator or Superadministrator |

A Render cannot select another release or add a family absent from its Atlas. New Renders inherit all Atlas selections. Changing an Atlas release preserves existing Render exclusions. Removing a family clears its exclusions; adding it later enables it by default.

Project restrictions select families, not releases. Different worlds in the same Project can use different extension versions. Enabling availability does not activate extensions or upgrade any existing selection.

Saving a selection does not render. When effective extensions change, use **Rebuild Render** for an existing map; incremental Update is blocked to prevent mixing old models/textures with new resources. Existing published maps remain visible until another job runs.

## Install and register a release

Native addons execute Java code inside the render worker. Only the Superadministrator can approve them. Project users cannot upload addons, supply URLs, or provide execution commands.

1. Obtain and review the upstream files. Choose artifacts matching the installed BlueMap runtime and the intended Minecraft/mod versions.
2. Place them under `BLUEMAP_EXTENSIONS_DIR`, which defaults to `data/extensions/`. For example, `data/extensions/create-support/1.0.0/`.
3. Open **Panel Settings -> Rendering Extensions** and choose **Scan Extension Files**. Discovered files are grouped by relative folder; absolute installation paths are not displayed.
4. Choose **Create Package with These Files**, or **Add to an existing package**. Scanning discovers files without registering or enabling them.
5. Give the package a descriptive name such as **Create support**. Its internal identifier is generated automatically; an optional project website is available under **Optional package details**. Creating a package continues directly to its first release.
6. Review the suggested release label and selected files. Check the files to include, adjust their numeric load order if needed, and fill in normal compatibility fields and requirement rows. Choose **Register Release** to record the selection and checksums.

Compose mounts `./data/extensions` read-only into both application containers. Create the directory on the host and restart/recreate containers after updating Compose. Native development uses the same configured directory. The scan and file picker use paths relative to that root, so administrators do not have to enter container paths. Filesystem links and paths escaping the directory are rejected.

The picker identifies native addon JARs by their `bluemap.addon.json` descriptor and shows the addon version when the descriptor supplies one. Resource archives and folders are listed separately. Invalid files are reported; the scan does not execute addons. An executable addon cannot be registered as a resource pack. Load order is numeric, followed by package identifier and path; later packs override earlier packs. One release can bundle several supporting files so users enable the entire combination together.

SHA-256 hashes are recorded automatically when registering. Selected files are revalidated on submission, and file types and hashes cannot be supplied by the browser to bypass validation. Release contents, notes, and requirements are immutable after registration: create a new release/revision for changes. Availability can be toggled separately. Do not overwrite or remove files needed by selected releases or paused jobs.

The panel does not automatically download/install updates or discover catalog releases by inspecting arbitrary mods folders. Existing Minecraft resource-source folders continue to supply models and textures through `--mods`; their JARs are never copied into native-addon packs.

## Delete unused packages and releases

Superadministrators can choose **Delete Package** on a package, or expand a release and choose **Delete Release**. The next page shows either a deletion confirmation or the references preventing deletion. Opening the page does not delete anything; usage is checked again when the confirmation is submitted.

A release cannot be deleted while selected by any Atlas, including an archived Atlas, or pinned in a queued, running, stopping, pausing, or paused job's snapshot. Packages also cannot be deleted while referenced by Project extension policies, Render exclusions, or another package's release dependencies/conflicts.

Deleting an unused package removes all its unused releases together. If any release is in use, the entire operation is blocked. Installed files, rendered maps, and historical job snapshots are kept. Scanning can rediscover retained files after their catalog entries have been removed.

## Declare compatibility

The release editor provides BlueMap and Minecraft version fields, loader checkboxes, and repeatable required-mod rows. For example:

| Field | Example |
| :--- | :--- |
| BlueMap version | `5.22` |
| Minecraft version | `1.20.1` |
| Supported mod loaders | Forge |
| Required mod identifier | `create` |
| Mod version requirement | `6.0.8` |

Plain numeric versions mean an exact match. Leave a runtime/game requirement blank when unknown; leave a complete mod row blank when no mod is required. A mod identifier with a blank requirement means that mod must be present, with any version.

Numeric rules support `==`, `!=`, `>=`, `<=`, `>`, `<`, comma-separated requirements, and equality wildcards such as `==1.20.*`. `*` accepts any version but a required mod must still be present. Unconventional versions such as `0.5.1j` are shown as unverified when a numeric comparison is needed.

Under **Optional package dependencies and conflicts**, choose required packages from the catalog and enter their release requirements. Select conflicting packages with checkboxes. No dependency is automatically enabled or replaced. Files bundled inside this release do not need separate package dependencies.

Compatibility uses the Render's effective Minecraft version and resource source, including its overrides. Forge/NeoForge TOML and Fabric/Quilt JSON metadata are read as data; filenames alone do not determine mod versions. BlueMap JAR metadata identifies supported runtime versions when possible. Missing metadata is labelled unverified.

Known incompatibilities, missing dependencies, conflicts, missing artifacts, and unavailable selections block new affected terrain jobs. Unknown compatibility produces a warning and permits execution of approved files. Matching declarations does not establish complete rendering support; keep actual tested combinations and limitations in release notes.

## Jobs, resume, and output

The worker freezes the effective releases, hashes/order, compatibility results, resource context, and identifiable runtime hash on first execution. Queueing alone does not freeze the selection. The same job resumes with its original configuration after Atlas edits or availability changes. Missing or altered pinned artifacts/runtime prevent resume instead of triggering substitutions.

Each managed Render uses directories below `BLUEMAP_CONFIG_DIR/renders/<id>/` for terrain and addon-free marker execution. Approved artifacts are copied into its packs directory after verification, preventing catalog file edits from changing a running process. A per-Render process lock prevents jobs from mutating that directory concurrently. Different Renders can run with different extensions.

BlueMap also writes viewer settings at startup. Managed Renders generate viewer files under `BLUEMAP_WEBROOT_DIR/viewers/<id>/` to avoid concurrent writes to shared viewer settings. The existing authenticated asset URL resolves the correct viewer internally; map output remains in `BLUEMAP_WEBROOT_DIR/maps/<map-id>/`. Direct requests for another Render's viewer directory are rejected. Production Nginx continues using the same internal webroot location; no public viewer alias is needed.

Profiles stay separate. The default command already uses `-c "{config_dir}"`, which points BlueMap to the correct packs. Custom commands must honor that placeholder. Extension-free legacy Renders keep their current behavior until they move to managed execution. Once migrated, a Render remains isolated even if all its extensions are disabled.

Marker-only publication uses its own pack-free configuration, does not require a terrain rebuild, and does not change the successful terrain extension baseline. Rebuild failures retain the previous baseline and preserve existing backup restoration.

If global packs were installed manually, register and deliberately migrate them before using managed execution. The first transition is blocked while global packs are present, rather than silently importing executable code or discarding existing customization. The panel does not remove these files automatically.

## Initial Create bundle

Candidate upstream components for BlueMap 5.22 are:

- [BluemapCreateEntityAddon 1.2.2, 5.22+ build](https://modrinth.com/mod/bluemapcreateentityaddon/version/kZOehvko).
- [BlueMapModelLoaders 0.5.0](https://github.com/Uiniel/BlueMapModelLoaders/releases/tag/v0.5.0).
- [BlueMap Create Resource Pack v1](https://github.com/Uiniel/BlueMap-Create-Resource-Pack/releases/tag/v1).

Do not substitute the Create entity addon build requiring BlueMap 5.24+ into a 5.22 runtime. These files are downloaded separately; upstream binaries are not bundled in the repository or installed automatically by migrations.

Use a small saved-world area to inspect contraptions, tracks, and representative machines before declaring a combination supported. Static train placement and arbitrary Create addon coverage are not guaranteed. Live train APIs and viewer scripts are outside this feature.

## Validation and manual inspection

Automated coverage includes discovery, package creation, structured compatibility forms, forged or missing files, immutable hashes, permissions, and execution. The filesystem-link test is skipped on Windows accounts without permission to create symlinks. A temporary, isolated BlueMap CLI 5.22 run against one existing chunk of the local Minecraft 1.20.1 world loaded both native addons and the resource pack and produced 28 map output files. It used cached Minecraft resources; Mojang version lookup failed due to unavailable DNS, but rendering completed successfully. This verifies execution, not the appearance of particular Create objects.

The smoke run did not register a release or change selections in the panel's database. To inspect the feature manually:

1. Restart the application and worker after applying migrations. With Compose, rebuild/recreate both services so the new extension directory mount is present.
2. As Superadministrator, open **Panel Settings -> Rendering Extensions -> Scan Extension Files**. With the candidate files under `data/extensions/create-support/1.0.0/`, confirm all three files appear: `createentityaddon-1.2.2-5.22+.jar`, `BlueMapModelLoaders-0.5.0.jar`, and `BlueMap-Create-Resource-Pack.zip`. Choose **Create Package with These Files**, name it **Create support**, and continue. If the package already exists, use **Add to an existing package** instead. Confirm the release label is `1.0.0` and all three files are selected. Use the exact-version compatibility example above for the local Minecraft 1.20.1 / Create 6.0.8 / Forge candidate, then register the release. Treat other Minecraft/loader/mod combinations as separate validation work.
3. Open an Atlas's **Rendering Extensions** page, select the release, save, and reload. Confirm the selection persists. In **Edit Render -> Rendering Extensions**, confirm only Atlas-enabled families appear and that excluding one persists after saving.
4. Use a test Render with a small box mask containing known saved Create objects. After enabling its inherited bundle, choose **Rebuild Render** if it already has terrain. Check the job's **Frozen Rendering Extensions** section and logs for the selected release and addon initialization.
5. Open the completed map and inspect a known contraption or windmill, straight/curved/sloped tracks, and representative machinery. Confirm the viewer and ordinary terrain still load. Record missing or malformed objects and any addon errors; a successful job alone does not establish their visual support.

For interface feedback, identify the page and affected control. For rendering feedback, include the Minecraft/Create/loader versions, object type, coordinates, and relevant job errors.

