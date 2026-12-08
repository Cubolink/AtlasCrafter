"""Bounded pages of raw output, independent of live summary polling."""

from bisect import bisect_right

from django.core.cache import cache
from django.db.models import Func, IntegerField

PAGE_BYTES = 256 * 1024
PAGE_CHUNKS = 1000


class ByteLength(Func):
    function = "OCTET_LENGTH"
    output_field = IntegerField()

    def as_sqlite(self, compiler, connection, **extra_context):
        return super().as_sql(compiler, connection, template="LENGTH(CAST(%(expressions)s AS BLOB))", **extra_context)


def page_index(job, stream):
    """Stable pages grow from the beginning; cache only IDs, sizes, and counts."""
    source = job.log_chunks.filter(stream=stream)
    newest = source.order_by("-pk").values_list("pk", flat=True).first() or 0
    key = f"job-output-pages:v1:{job.pk}:{job.created_at.isoformat()}:{stream}"
    index = cache.get(key)
    if not index or index["last_id"] > newest:
        index = {"last_id": 0, "pages": []}
    if newest > index["last_id"]:
        metadata = source.filter(pk__gt=index["last_id"], pk__lte=newest).annotate(output_bytes=ByteLength("content"))
        for pk, length in metadata.order_by("pk").values_list("pk", "output_bytes").iterator(chunk_size=200):
            pages = index["pages"]
            if not pages or pages[-1]["count"] >= PAGE_CHUNKS or pages[-1]["bytes"] + length > PAGE_BYTES:
                pages.append({"first": pk, "last": pk, "bytes": 0, "count": 0})
            pages[-1]["last"] = pk
            pages[-1]["bytes"] += length
            pages[-1]["count"] += 1
            index["last_id"] = pk
    cache.set(key, index, 300)
    return index


def page_info(job, stream):
    index = page_index(job, stream)
    return {"stream": stream, "total_pages": len(index["pages"]), "latest_id": index["last_id"]}


def log_page(job, stream, *, after=None, before=None, page=None):
    from renders.logs import APP_PREFIXES
    source = job.log_chunks.filter(stream=stream)
    index = page_index(job, stream)
    pages = index["pages"]
    selected = 0
    query = source
    if page is not None or (after is None and before is None):
        selected = len(pages) if page in (None, "latest") else min(page, len(pages))
        if selected:
            boundary = pages[selected - 1]
            query = query.filter(pk__gte=boundary["first"], pk__lte=boundary["last"]).order_by("pk")
        else:
            query = query.none()
    elif after is not None:
        query = query.filter(pk__gt=after).order_by("pk")
    else:
        if before is not None:
            query = query.filter(pk__lt=before)
        query = query.order_by("-pk")
    rows, size = [], 0
    for chunk in query[:PAGE_CHUNKS].iterator(chunk_size=20):
        length = len(chunk.content.encode("utf-8"))
        if rows and size + length > PAGE_BYTES:
            break
        origin = "panel" if chunk.origin == "legacy" and chunk.content.startswith(APP_PREFIXES) else chunk.origin
        rows.append({"id": chunk.pk, "content": chunk.content, "origin": origin})
        size += length
    if before is not None:
        rows.reverse()
    first = rows[0]["id"] if rows else None
    last = rows[-1]["id"] if rows else after
    if not selected and pages:
        selected = bisect_right([item["first"] for item in pages], last or index["last_id"])
    return {"stream": stream, "chunks": rows, "first_id": first, "last_id": last,
            "pagination": {"page": selected, "total_pages": len(pages)},
            "has_older": bool(first and source.filter(pk__lt=first).exists()),
            "has_newer": bool(last and source.filter(pk__gt=last).exists())}
