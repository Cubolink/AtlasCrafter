/* Output reconstruction is independent of DOM layout and network pagination. */
((root) => {
  const LIMIT = 1024 * 1024;
  const byteLength = (text) => new TextEncoder().encode(text).length;

  function reconstruct(chunks) {
    const complete = [];
    let pending = "";
    let previousCR = false;
    for (const chunk of chunks) {
      if (chunk.origin === "panel") {
        const text = chunk.content.replace(/\r\n?/g, "\n");
        complete.push(text.endsWith("\n") ? text : text + "\n");
        continue;
      }
      for (const character of chunk.content) {
        if (character === "\n" && previousCR) {
          previousCR = false;
        } else if (character === "\r" || character === "\n") {
          if (pending || !previousCR) complete.push(pending + "\n");
          pending = "";
          previousCR = character === "\r";
        } else {
          previousCR = false;
          pending += character;
        }
      }
    }
    return complete.join("") + pending;
  }

  class OutputBuffer {
    constructor(limit = LIMIT) {
      this.limit = limit;
      this.rows = [];
      this.bytes = 0;
      this.hasOlder = false;
      this.following = true;
      this.page = 0;
      this.totalPages = 0;
    }
    get first() { return this.rows[0]?.id ?? null; }
    get last() { return this.rows.at(-1)?.id ?? 0; }
    replace(page, following = true) {
      this.rows = [];
      this.bytes = 0;
      this.hasOlder = page.has_older;
      this.following = following;
      this.page = page.pagination?.page || 0;
      this.totalPages = page.pagination?.total_pages || 0;
      this.append(page);
    }
    append(page) {
      const ids = new Set(this.rows.map((row) => row.id));
      for (const row of page.chunks) {
        if (ids.has(row.id)) continue;
        ids.add(row.id);
        this.rows.push(row);
        this.bytes += byteLength(row.content);
      }
      this.rows.sort((a, b) => a.id - b.id);
      while (this.bytes > this.limit && this.rows.length > 1) {
        this.bytes -= byteLength(this.rows.shift().content);
        this.hasOlder = true;
      }
    }
    text() { return reconstruct(this.rows); }
  }

  function preview(stream = {}) {
    const first = stream.first_lines || [];
    const count = stream.line_count || 0;
    return { first: first.join("\n"), skipped: Math.max(0, count - first.length - 1),
      last: count > first.length ? stream.last_line || "" : "" };
  }

  const api = { OutputBuffer, reconstruct, preview };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.RenderJobOutput = api;
})(globalThis);
