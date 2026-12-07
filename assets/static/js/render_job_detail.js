(() => {
  const state = document.getElementById("render-job-state");
  if (!state || state.dataset.active !== "true") return;
  let cursor = Number(state.dataset.logCursor);
  const connection = document.getElementById("job-log-connection");
  const setHidden = (id, hidden) => {
    const element = document.getElementById(id);
    if (element) element.hidden = hidden;
  };

  async function poll() {
    let delay = 2000;
    try {
      const url = new URL(state.dataset.statusUrl, window.location.href);
      url.searchParams.set("after", cursor);
      const response = await fetch(url, {
        headers: { Accept: "application/json" }, cache: "no-store",
      });
      if (!response.ok) throw new Error("Job status unavailable");
      const data = await response.json();
      connection.hidden = true;
      const status = document.getElementById("job-status");
      status.className = `status-${data.job.status}`;
      status.textContent = data.job.status_label;
      document.getElementById("job-exit-code").textContent = data.job.exit_code ?? "-";
      const command = data.job.command || [];
      document.getElementById("job-command").textContent = command.join(" ");
      setHidden("job-command-panel", command.length === 0);
      for (const [id, value] of [
        ["job-started", data.job.started_at], ["job-finished", data.job.finished_at],
      ]) {
        document.getElementById(id).textContent = value ? new Date(value).toLocaleString() : "-";
      }
      setHidden("cancel-job-form", !data.can_cancel);
      setHidden("stop-job-form", !data.can_stop);
      setHidden("pause-job-form", !data.can_pause);
      setHidden("resume-job-form", !data.can_resume);
      setHidden("job-stopping", data.job.status !== "stopping");
      setHidden("job-pausing", data.job.status !== "pausing");
      setHidden("job-paused", data.job.status !== "paused");
      for (const chunk of data.logs) {
        const article = document.createElement("article");
        const stream = document.createElement("strong");
        stream.textContent = chunk.stream;
        const time = document.createElement("span");
        time.className = "muted";
        time.textContent = ` ${new Date(chunk.created_at).toLocaleString()}`;
        const content = document.createElement("pre");
        content.textContent = chunk.content;
        article.append(stream, time, content);
        document.getElementById("job-log-chunks").append(article);
        document.getElementById("job-no-logs")?.remove();
        cursor = chunk.id;
      }
      if (!data.active && !data.has_more_logs) return;
      if (data.has_more_logs) delay = 0;
    } catch {
      connection.hidden = false;
    }
    window.setTimeout(poll, delay);
  }
  window.setTimeout(poll, 2000);
})();
