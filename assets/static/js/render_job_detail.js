(() => {
  const state = document.getElementById("render-job-state");
  if (!state || !window.RenderJobOutput) return;
  const { OutputBuffer, preview } = window.RenderJobOutput;
  const element = (id) => document.getElementById(id);
  const hidden = (id, value) => { if (element(id)) { element(id).hidden = value; element(id).classList.toggle("hidden", value); } };
  const initial = JSON.parse(element("job-initial-state").textContent);
  let summary = initial.summary;
  let active = initial.active;
  let mode = "preview";
  let stream = summary.streams.stdout?.line_count ? "stdout" : summary.streams.stderr?.line_count ? "stderr" : "stdout";
  const buffers = { stdout: new OutputBuffer(), stderr: new OutputBuffer() };
  const loaded = { stdout: false, stderr: false };
  const scrollPositions = { stdout: 0, stderr: 0 };
  const observedCursors = { stdout: 0, stderr: 0 };
  let displayedStream = stream;
  let outputRequest = null;
  let generation = 0;
  let busy = false;

  function time(value) { return value ? new Date(value).toLocaleString() : ""; }
  function duration(seconds) {
    seconds = Math.round(seconds);
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const remaining = seconds % 60;
    return [hours && `${hours} h`, minutes && `${minutes} min`, (!hours && remaining) && `${remaining} s`].filter(Boolean).join(" ") || "0 s";
  }

  function renderStatus(data) {
    active = data.active;
    summary = data.summary;
    if (data.output_paging) buffers[data.output_paging.stream].totalPages = data.output_paging.total_pages;
    element("job-status").className = `status-${data.job.status}`;
    element("job-status").textContent = data.job.status_label;
    element("job-exit-code").textContent = data.job.exit_code ?? "-";
    element("job-command").textContent = (data.job.command || []).join(" ");
    hidden("job-command-panel", !data.job.command?.length);
    element("job-started").textContent = time(data.job.started_at) || "-";
    element("job-finished").textContent = time(data.job.finished_at) || "-";
    for (const [id, allowed] of [["cancel-job-form", data.can_cancel], ["stop-job-form", data.can_stop], ["pause-job-form", data.can_pause], ["resume-job-form", data.can_resume]]) hidden(id, !allowed);
    for (const status of ["stopping", "pausing", "paused"]) hidden(`job-${status}`, data.job.status !== status);
    const progress = summary.progress;
    element("job-progress-label").textContent = progress.label;
    element("job-progress-percent").textContent = progress.percent == null ? "" : `${Number(progress.percent).toFixed(2)}%`;
    if (progress.percent == null) element("job-progress-bar").removeAttribute("value");
    else element("job-progress-bar").value = progress.percent;
    hidden("job-progress-bar", progress.percent == null && data.job.status !== "running");
    element("job-progress-context").textContent = [progress.map_id && `Map: ${progress.map_id}`, progress.observed_at && `Reported ${time(progress.observed_at)}`].filter(Boolean).join(" · ");
    element("job-progress-eta").textContent = progress.eta_seconds != null ? `About ${duration(progress.eta_seconds)} remaining (reported estimate)` : progress.eta_text ? `Reported ETA: ${progress.eta_text}` : "";
    element("job-latest-line").textContent = summary.latest?.line || "No output yet.";
    element("job-latest-meta").textContent = summary.latest ? `${summary.latest.stream} · ${time(summary.latest.observed_at)}` : "";
    renderOutput();
  }

  function renderOutput() {
    document.querySelectorAll("[data-output-mode]").forEach((button) => {
      const selected = button.dataset.outputMode === mode;
      button.setAttribute("aria-pressed", String(selected));
      button.classList.toggle("btn-primary", selected);
      button.classList.toggle("btn-outline", !selected);
    });
    document.querySelectorAll("[data-output-stream]").forEach((button) => {
      const selected = button.dataset.outputStream === stream;
      button.setAttribute("aria-pressed", String(selected));
      button.classList.toggle("btn-primary", selected);
      button.classList.toggle("btn-outline", !selected);
    });
    document.querySelectorAll("[data-stream-count]").forEach((badge) => { badge.textContent = summary.streams[badge.dataset.streamCount]?.line_count || 0; });
    hidden("job-output-preview", mode !== "preview");
    hidden("job-output-full", mode === "preview");
    const help = { preview: "First three lines and the latest line. Choose Scroll or Expand to read full output.", scroll: "Full output in a scrollable window.", expand: "Full output grows with the page, without an inner scrollbar." };
    element("job-output-mode-help").textContent = help[mode];
    if (mode === "preview") {
      const output = preview(summary.streams[stream]);
      element("job-output-first").textContent = output.first || `No ${stream} output yet.`;
      element("job-output-omitted").textContent = `⋯ ${output.skipped.toLocaleString()} lines omitted ⋯`;
      hidden("job-output-omitted", !output.skipped);
      element("job-output-last").textContent = output.last;
      hidden("job-output-last", !output.last);
      return;
    }
    const buffer = buffers[stream];
    const consoleElement = element("job-output-text");
    const atBottom = consoleElement.scrollHeight - consoleElement.scrollTop - consoleElement.clientHeight < 32;
    const top = consoleElement.scrollTop;
    consoleElement.classList.toggle("job-output-scroll", mode === "scroll");
    consoleElement.classList.toggle("job-output-expand", mode === "expand");
    const text = loaded[stream] ? buffer.text() || `No ${stream} output yet.` : "Loading output…";
    if (consoleElement.textContent !== text) {
      consoleElement.textContent = text;
      if (mode === "scroll") consoleElement.scrollTop = displayedStream !== stream ? scrollPositions[stream] : atBottom && buffer.following ? consoleElement.scrollHeight : top;
    }
    displayedStream = stream;
    const paginated = loaded[stream] && buffer.totalPages > 1;
    hidden("job-output-pagination", !paginated);
    element("job-output-range").textContent = !loaded[stream] ? "" : !paginated ? "Showing all captured output." : buffer.page < buffer.totalPages ? "Newer output is available on later pages; the live summary continues above." : "Following the latest output page.";
    element("job-output-page-label").textContent = `Page ${buffer.page} of ${buffer.totalPages}`;
    element("job-output-first-page").disabled = busy || buffer.page <= 1;
    element("job-output-previous").disabled = busy || buffer.page <= 1;
    element("job-output-next").disabled = busy || buffer.page >= buffer.totalPages;
    element("job-output-latest").disabled = busy || buffer.page >= buffer.totalPages;
    consoleElement.setAttribute("aria-busy", String(busy));
    updateBottomButton();
  }

  function updateBottomButton() {
    const output = element("job-output-text");
    hidden("job-output-bottom", mode !== "scroll" || !loaded[stream] || busy || output.scrollHeight - output.scrollTop - output.clientHeight < 32);
  }

  async function loadOutput(kind = "initial", targetPage = null) {
    if (mode === "preview") return;
    outputRequest?.abort();
    const controller = new AbortController();
    outputRequest = controller;
    const requestNumber = ++generation;
    const selected = stream;
    const buffer = buffers[selected];
    const requestCursor = summary.cursor || 0;
    const output = element("job-output-text");
    const atBottom = output.scrollHeight - output.scrollTop - output.clientHeight < 32;
    busy = true;
    hidden("job-output-error", true);
    renderOutput();
    try {
      const url = new URL(state.dataset.logsUrl, window.location.href);
      url.searchParams.set("stream", selected);
      url.searchParams.set("page", kind === "page" ? targetPage : "latest");
      const response = await fetch(url, { headers: { Accept: "application/json" }, cache: "no-store", signal: controller.signal });
      if (!response.ok) throw new Error("Output unavailable");
      const page = await response.json();
      if (requestNumber !== generation) return;
      observedCursors[selected] = requestCursor;
      if (kind === "refresh" && loaded[selected] && page.pagination.page !== buffer.page && (mode !== "scroll" || !atBottom)) {
        // Do not replace the page underneath someone reading older output.
        buffer.totalPages = page.pagination.total_pages;
        buffer.following = false;
      } else {
        buffer.replace(page, kind !== "page" || page.pagination.page === page.pagination.total_pages);
        loaded[selected] = true;
        renderOutput();
        if (mode === "scroll" && (kind === "latest" || kind === "initial")) output.scrollTop = output.scrollHeight;
        if (mode === "scroll" && kind === "page") output.scrollTop = 0;
        if (mode === "expand" && kind === "latest") output.scrollIntoView?.({ block: "end" });
        if (mode === "scroll") scrollPositions[selected] = output.scrollTop;
      }
    } catch (error) {
      if (error.name !== "AbortError" && requestNumber === generation) hidden("job-output-error", false);
    } finally {
      if (requestNumber === generation) { busy = false; renderOutput(); }
    }
  }

  document.querySelectorAll("[data-output-mode]").forEach((button) => button.addEventListener("click", () => {
    const previous = mode;
    if (mode === "scroll") scrollPositions[stream] = element("job-output-text").scrollTop;
    mode = button.dataset.outputMode;
    if (mode === "preview") { outputRequest?.abort(); generation += 1; busy = false; }
    renderOutput();
    if (mode === "scroll" && previous !== "scroll" && loaded[stream]) element("job-output-text").scrollTop = scrollPositions[stream];
    if (mode !== "preview" && (!loaded[stream] || (previous === "preview" && buffers[stream].following))) loadOutput(loaded[stream] ? "refresh" : "initial");
  }));
  document.querySelectorAll("[data-output-stream]").forEach((button) => button.addEventListener("click", () => {
    if (mode === "scroll") scrollPositions[stream] = element("job-output-text").scrollTop;
    outputRequest?.abort(); generation += 1; busy = false;
    stream = button.dataset.outputStream;
    renderOutput();
    if (mode !== "preview" && !loaded[stream]) loadOutput("initial");
    else if (mode !== "preview" && buffers[stream].following) loadOutput("refresh");
  }));
  element("job-output-first-page").addEventListener("click", () => loadOutput("page", 1));
  element("job-output-previous").addEventListener("click", () => loadOutput("page", buffers[stream].page - 1));
  element("job-output-next").addEventListener("click", () => loadOutput("page", buffers[stream].page + 1));
  element("job-output-latest").addEventListener("click", () => loadOutput("latest"));
  element("job-output-bottom").addEventListener("click", () => {
    element("job-output-text").scrollTop = element("job-output-text").scrollHeight;
    scrollPositions[stream] = element("job-output-text").scrollTop;
    updateBottomButton();
  });
  element("job-output-text").addEventListener("scroll", updateBottomButton);

  async function poll() {
    try {
      const url = new URL(state.dataset.statusUrl, window.location.href);
      url.searchParams.set("include_logs", "0");
      if (mode !== "preview") url.searchParams.set("output_stream", stream);
      const response = await fetch(url, { headers: { Accept: "application/json" }, cache: "no-store" });
      if (!response.ok) throw new Error("Job status unavailable");
      renderStatus(await response.json());
      hidden("job-log-connection", true);
      if (mode !== "preview" && buffers[stream].following && !busy && (!loaded[stream] || (summary.cursor || 0) > observedCursors[stream])) loadOutput(loaded[stream] ? "refresh" : "initial");
    } catch { hidden("job-log-connection", false); }
    if (active) window.setTimeout(poll, 2000);
  }

  renderStatus(initial);
  if (active) window.setTimeout(poll, 2000);
})();
