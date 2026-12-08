# User guide

[Back to README](../README.md) · [Installation](GETTING_STARTED.md)

## Your first map

These steps assume the panel and render worker are running and the CLI jar is configured. Sign in with the superuser created during installation.

1. **Discover sources.** Open **Panel Settings → Minecraft Sources** and scan the configured roots. Check that your world was found and is active. Each world needs `level.dat`. Server/modpack resource sources can be detected or registered here too.
2. **Create a BlueMap Profile.** Under **Panel Settings → BlueMap Profiles**, create the default CLI profile. It provides the config and command templates Renders use.
3. **Create a Project.** Under **Panel Settings → Manage Projects**, create a Project, choose its default profile, and select the world folders it may use.
4. **Create an Atlas.** Open the Project from **Projects**. In **Create Atlas**, select a visible world folder and give it a display name. The Atlas represents that one physical save.
5. **Create a Render.** Open the Atlas and use **Create Render**. Select a name, dimension, and preset. You can add more Renders for the same Atlas later.
6. **Review settings.** On the Render page, use **Manage → Edit Render** to adjust resources, lighting, camera options, and masks. **Manage → Preview Config** shows generated content without writing files.
7. **Queue a render.** Select **Trigger render**. Open the job for logs or use **Panel Settings → Render Jobs**. BlueMap's [first-run resource notice](GETTING_STARTED.md#bluemaps-first-run) may need attention before the first success.
8. **Explore the map.** The Render page embeds the protected BlueMap viewer once output exists. Members with Project access can open it too.

Source visibility, Atlas creation, and Render creation are separate steps. Scanning sources alone does not create maps in Projects.

### Minecraft source discovery

The **Minecraft Sources** screen lists discovered server roots, world folders, and associated mod resources. This deployment includes Forge and NeoForge sources; the contents of your tree depend on the folders you mount.

![Minecraft Sources page with scan and manual-registration controls and a discovered tree of world folders and Forge/NeoForge resources.](images/minecraft-sources.png)

*Source discovery in an ICGO Create deployment. Select which discovered worlds a Project may use before creating its Atlases.*

## Projects, Atlases, and Renders

![Workflow diagram showing a Project containing an Atlas and multiple Renders, followed by configuration, queued BlueMap jobs, and protected viewing.](images/workflow.svg)

| Object | What you manage |
| :--- | :--- |
| Project | A collection of worlds, its pool of allowed world folders, and user memberships. |
| Atlas | One selected world folder within the Project. |
| Render | A BlueMap configuration for the Atlas: dimension, visual settings, resources, masks, and markers. |
| World Folder | The source save on disk, separate from generated map output. |

For example, a **Survival Server** Project can have a **Survival World** Atlas with **Overworld Day**, **Overworld Night**, and **The Nether** Renders. An archive Project can hold Atlases for previous seasons.

## User access

A superadministrator creates users through **Panel Settings → Users** and assigns Project access. A person may have different roles in different Projects.

| Role | Access |
| :--- | :--- |
| Superadministrator | Global administration, including Projects, source visibility, profiles, memberships, and all Render workflows. |
| Staff | Panel Settings, user management within staff constraints, and job monitoring. Project/map access and management still depend on membership unless also a superuser. |
| Project Administrator | Manage Atlases, Renders, config, markers, and jobs in assigned Projects. |
| Project User | Browse defined Atlases/Renders, Project members, and world folders in use; open permitted maps. Cannot change config or trigger renders. |

Both the viewer page and individual map files require access. Sharing a Render URL does not grant membership.

## Editing Render settings

Use **Manage → Edit Render** for the form-based editor. It covers dimension/preset selection, colors and lighting, start position, masks, viewer options, and Minecraft resources. Advanced fields are collapsible.

Resource modes let you inherit world/server defaults, use vanilla resources, choose a registered source, or use a custom mods path when permitted. Custom paths are restricted to superusers and must remain inside configured source roots.

Edits save to the database. A subsequent job writes the generated `.conf` and updates the map. Preview does not write files or create revisions. The **Raw Config** panel is read-only; importing arbitrary edits into the forms is not supported yet.

## Updating and rebuilding maps

| Action | Use | Effect |
| :--- | :--- | :--- |
| Trigger render | Routine world updates. | Queues a normal incremental render for this Render. |
| Manage → Rebuild Render | Regenerate existing tiles after resource/config changes. | Queues a forced rebuild; existing output is staged and restored if BlueMap fails or times out. |
| Publish Markers | Publish saved marker drafts. | Queues a marker-only BlueMap operation without rendering terrain. |

The worker executes the queue independently of the browser. Keep it running even if you close the panel. Default concurrency is one job at a time.

Users who can trigger a Render can cancel queued jobs and stop, pause, or resume their jobs. These controls are available on **Panel Settings → Render Jobs** (for users with panel access) and the job detail page. Staff inspection access alone does not grant these permissions.

A stop request changes the status to **Stopping** while the worker asks BlueMap to shut down. It is normally noticed within half a second. On Linux, BlueMap has up to 30 seconds to save before forced termination; rebuild cleanup and slow storage can add time before the final **Canceled** status. An ordinary update keeps output already written; a stopped rebuild restores the previous output.

**Pause** changes a running job to **Pausing**, cleanly shuts down BlueMap, and leaves it **Paused** with no renderer consuming CPU or memory. **Resume** queues the same job using its saved command, map configuration, and marker snapshot. BlueMap reloads assets and reuses completed map tiles; some unfinished work can repeat. A paused rebuild retains both its partial new output and the previous map backup. Resume continues without staging or forcing all tiles again. Stop cancels it and restores the previous map.

A paused job reserves its Render, preventing another job or archiving that Render, but frees worker capacity for other Renders. Render edits made while paused apply to a new job; Resume uses the saved settings. The job overview's elapsed time includes time spent paused.

Normal `docker compose stop` and `docker compose down` request this same pause before the worker exits. Running jobs stay paused after the container starts again until you select **Resume**. Queued jobs stay queued and are eligible to run when the worker starts. During worker shutdown, BlueMap gets up to 5 seconds to save before forced termination, leaving time to record the paused state within Docker's 10-second stop limit. This shorter deadline also applies if a manual Stop or Pause is already in progress. Some unfinished work may repeat on Resume if BlueMap cannot save in time. The host's own shutdown deadline may be shorter; force-kills and crashes use interrupted-job recovery as a fallback.

Renders have no runtime limit by default. An explicitly configured positive `BLUEMAP_RENDER_TIMEOUT_SECONDS` applies to each uninterrupted BlueMap invocation. Job detail updates status and captured output automatically while a job is unfinished. Output is retained after failure, timeout, pause, or a stop. Scheduled execution is not implemented.

### Reading job output

The job detail page shows the latest output line and, when BlueMap reports it, the map's percentage and estimated remaining time. The ETA is the last estimate supplied by BlueMap, with its report time; it does not count down between reports. A map reaching 100% can still be followed by job finalization. The job status determines whether the operation actually succeeded.

The **Output** panel has separate **Stdout** and **Stderr** streams and three view buttons:

| View | Behavior |
| :--- | :--- |
| Preview | Default: the first three nonempty lines, an omitted-line indicator when needed, and the latest line. |
| Scroll | Read output in a fixed-height, scrollable console. |
| Expand | Read the same output expanded into the page, without an inner scrollbar. |

Full output loads when you select Scroll or Expand. Page controls stay hidden when all output fits on one page. Larger histories show **Page X of Y**, arrows for the first, previous, and next pages, and **Latest page** to return to the live end. Each page holds up to 256 KiB or 1000 stored chunks; earlier pages keep their numbering as new output arrives. Reading an older page does not stop the compact live summary.

In Scroll mode, **Jump to bottom** moves to the end of the current page without loading a different page. It appears when you scroll above the bottom. New lines follow automatically while you are at the bottom; reading above it keeps your position. If a new page starts while you are reading, use **Latest page** to open it.

Pause retains the last reported percentage and hides its old ETA. Resume waits for a fresh report before presenting a current estimate. Resource loading, marker publication, and unrecognized BlueMap output can have no percentage; their logs and job status remain available. Older stored jobs are summarized when first opened.

After an unclean container or worker interruption, the worker recovers jobs whose executions have ended. They become **Failed**, or **Canceled** if a stop was requested. Start a new job to retry; ordinary updates can reuse completed output. Cleanly paused jobs are left paused. Jobs created before ownership tracking require the [one-time recovery procedure](GETTING_STARTED.md#jobs-left-running-after-a-worker-restart).

A rebuild may make the map unavailable while it runs. Restoring old output after failure does not undo saved Render settings.

## Marker workflow

Open **Manage → Manage Markers** on a Render with published output.

1. Create a **Marker Set** to group places, labels, or geometry.
2. Add a point of interest, styled label, line, area, or volume. Use the visible map as a coordinate guide and enter positions or vertices in the editor.
3. Save the drafts. The workspace identifies new, modified, and pending-removal items relative to the last successful publication.
4. Select **Publish Markers** when ready. The worker writes configuration and asks BlueMap to update markers. The publication baseline changes only after success.

The embedded viewer shows the **published** map. Draft edits are not overlaid. Selecting and saving markers preserves the mounted viewer and its camera; it reloads after publication completes.

Styled labels use predefined styles, colors, sizes, and symbols. The UI accepts no arbitrary HTML or raw HOCON for markers. Marker-only publication skips terrain rendering and source-world availability checks, but still needs the worker, CLI, and existing map output to be useful.

## Archiving and restoring

Archiving is a soft lifecycle state, separate from deleting files.

| Archived object | Effect |
| :--- | :--- |
| Project | Hidden from Projects. A superuser can manage its active state in Manage Projects. Normal child-management pages are blocked. |
| Atlas | Hidden from the Project's active Atlases. Administrators can restore it from Archived Atlases. |
| Render | Hidden from active Renders. Administrators can restore it from Archived Renders. |
| World Folder | Unavailable for new Atlases and terrain renders. Existing Atlases, Renders, and generated output stay available if their own states are active. |

Scans archive known folders whose `level.dat` disappeared and restore them when found again. Render-time guards also detect missing sources. Before restoring a source manually, make sure the save exists and is readable.

See [troubleshooting](GETTING_STARTED.md#troubleshooting) for path/worker/viewer problems.
