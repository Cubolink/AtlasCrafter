import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from accounts.models import ProjectMembership
from projects.models import Atlas, Project, ProjectVisibleWorld, Render, WorldFolder
from .logs import LINE_LIMIT, begin_attempt, eta_seconds, finish_attempt, parse_progress, public_summary
from .models import RenderJob, RenderLogChunk
from .services import resume_render_job
from .processes import run_bluemap_process


class ProgressParserTests(SimpleTestCase):
    def test_real_bluemap_output_with_decimal_comma_eta(self):
        report = parse_progress("[21:56:03 INFO] updating map 'icgo_overworld_render': 95.602% (ETA: 1,1 minutes)", {"icgo_overworld_render"})
        self.assertEqual(report["percent"], "95.60")
        self.assertEqual(report["eta_seconds"], 66)

    def test_example_precision_and_unknown_eta(self):
        report = parse_progress("[17:47:45 INFO] updating map 'map': 45.256% (ETA: 1,2 hours)", {"map"})
        self.assertEqual(report["percent"], "45.26")
        self.assertEqual(report["eta_seconds"], 4320)
        self.assertEqual(report["eta_text"], "1,2 hours")
        report = parse_progress("updating map 'map': 45,256% (ETA: unknown)", {"map"})
        self.assertEqual(report["percent"], "45.26")
        self.assertIsNone(report["eta_seconds"])

    def test_supported_units_and_unsupported_numbers(self):
        for text, seconds in (("1 hour 12 minutes", 4320), ("1.2 hours", 4320), ("30 sec", 30), ("2m", 120), ("0 seconds", 0)):
            self.assertEqual(eta_seconds(text), seconds)
        for text in ("-1 hour", "NaN hours", "about 2 hours", "1.2.3 hours", "2 days"):
            self.assertIsNone(eta_seconds(text))

    def test_unrelated_maps_addon_messages_and_invalid_percentages(self):
        for text in ("updating map 'other': 40%", "[Addon] 45.2% complete", "updating map 'map': 101%", "updating map 'map': -1%", "updating map 'map': NaN%"):
            self.assertIsNone(parse_progress(text, {"map"}), text)


class JobOutputTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("log-admin", is_superuser=True)
        self.project = Project.objects.create(name="Log project")
        world = WorldFolder.objects.create(display_name="World", source_path="/srv/world")
        ProjectVisibleWorld.objects.create(project=self.project, world_folder=world)
        atlas = Atlas.objects.create(project=self.project, world_folder=world, display_name="Atlas")
        self.render = Render.objects.create(atlas=atlas, display_name="Map", bluemap_map_id="test-map", dimension="minecraft:overworld")
        self.job = RenderJob.objects.create(render=self.render, status="running")
        self.client.force_login(self.user)

    def add(self, text, stream="stdout", origin="process"):
        return RenderLogChunk.objects.create(job=self.job, stream=stream, content=text, origin=origin)

    def summary(self):
        self.job.refresh_from_db()
        return public_summary(self.job)

    def test_split_lines_are_reassembled_and_progress_is_scoped_to_map_alias(self):
        self.add("[17:47:45 INFO] updating map 'test_map': 45.")
        self.assertIsNone(self.summary()["latest"])
        self.add("256% (ETA: 1,2 hours)\r\n")
        summary = self.summary()
        self.assertEqual(summary["progress"]["percent"], 45.26)
        self.assertEqual(summary["progress"]["eta_seconds"], 4320)
        self.assertEqual(summary["streams"]["stdout"]["line_count"], 1)
        self.assertIn("45.256%", summary["latest"]["line"])

    def test_real_child_process_capture_feeds_progress_and_both_streams(self):
        script = "import sys,time; sys.stdout.write(\"updating map 'test-map': 45.\"); sys.stdout.flush(); time.sleep(0.06); print('256% (ETA: 1,2 hours)'); sys.stderr.write('diagnostic without newline'); sys.stderr.flush()"
        with TemporaryDirectory() as root, override_settings(BLUEMAP_TMP_DIR=Path(root), BLUEMAP_CONFIG_DIR=Path(root), BLUEMAP_RENDER_TIMEOUT_SECONDS=5), patch("renders.processes.PROCESS_POLL_SECONDS", 0.02):
            result = run_bluemap_process(self.job, [sys.executable, "-u", "-c", script], os.environ.copy())
        self.assertEqual(result.returncode, 0)
        summary = self.summary()
        self.assertEqual(summary["progress"]["percent"], 45.26)
        self.assertEqual(summary["progress"]["eta_seconds"], 4320)
        self.assertEqual(summary["streams"]["stderr"]["last_line"], "diagnostic without newline")
        self.assertTrue(self.job.log_chunks.filter(origin="process", stream="stdout").exists())

    def test_panel_events_do_not_interrupt_partial_process_lines(self):
        self.add("updating map 'test-map': 12.")
        self.add("Pause requested.", origin="panel")
        self.add("5% (ETA: 2 minutes)\n")
        summary = self.summary()
        self.assertEqual(summary["streams"]["stdout"]["line_count"], 2)
        self.assertEqual(summary["progress"]["percent"], 12.5)

    def test_preview_and_pending_line_memory_are_bounded(self):
        self.add("\n".join(f"line {index}" for index in range(10000)) + "\n")
        self.add("x" * (LINE_LIMIT * 3), stream="stderr")
        summary = self.summary()
        self.assertEqual(summary["streams"]["stdout"]["first_lines"], ["line 0", "line 1", "line 2"])
        self.assertEqual(summary["streams"]["stdout"]["last_line"], "line 9999")
        self.assertEqual(len(self.job.log_summary["streams"]["stderr"]["pending"]), LINE_LIMIT)
        self.assertLess(len(json.dumps(summary)), 10000)

    def test_final_unterminated_line_survives_failure_and_crlf_boundaries(self):
        self.add("first\r")
        self.add("\nsecond\rthird")
        self.job.status = "failed"
        self.job.save(update_fields=["status"])
        summary = self.summary()
        self.assertEqual(summary["streams"]["stdout"]["line_count"], 3)
        self.assertEqual(summary["latest"]["line"], "third")

    def test_pause_and_resume_hide_stale_eta_and_accept_lower_fresh_progress(self):
        begin_attempt(self.job)
        self.add("updating map 'test-map': 60% (ETA: 1 hour)\n")
        self.job.status = "paused"
        self.job.save(update_fields=["status"])
        self.assertIsNone(self.summary()["progress"]["eta_seconds"])
        self.job.status = "running"
        self.job.save(update_fields=["status"])
        begin_attempt(self.job)
        self.assertEqual(self.summary()["progress"]["percent"], 60)
        self.assertIsNone(self.summary()["progress"]["eta_seconds"])
        self.add("updating map 'test-map': 20% (ETA: 2 minutes)\n")
        self.assertEqual(self.summary()["progress"]["percent"], 20)
        self.assertEqual(self.summary()["progress"]["eta_seconds"], 120)

    def test_resume_invalidates_eta_before_worker_has_started_its_next_process(self):
        self.add("updating map 'test-map': 60% (ETA: 1 hour)\n")
        self.job.status = "paused"
        self.job.save(update_fields=["status"])
        self.assertTrue(resume_render_job(self.job, self.user))
        self.job.status = "running"  # A worker claims it, then prepares configs/packs.
        self.job.save(update_fields=["status"])
        self.assertIsNone(self.summary()["progress"]["eta_seconds"])

    def test_resuming_legacy_job_invalidates_eta_before_first_summary_read(self):
        RenderLogChunk.objects.bulk_create([RenderLogChunk(job=self.job, origin="legacy", stream="stdout", content="updating map 'test-map': 60% (ETA: 1 hour)\n")])
        self.job.status = "paused"
        self.job.save(update_fields=["status"])
        self.assertTrue(resume_render_job(self.job, self.user))
        self.job.status = "running"
        self.job.save(update_fields=["status"])
        self.assertIsNone(self.summary()["progress"]["eta_seconds"])

    def test_map_100_percent_does_not_finish_job_and_stderr_does_not_fail_it(self):
        self.add("updating map 'test-map': 100% (ETA: 0 seconds)\n")
        self.add("Some diagnostic", stream="stderr", origin="panel")
        summary = self.summary()
        self.assertEqual(self.job.status, "running")
        self.assertIn("finalizing", summary["progress"]["label"])
        self.job.status = "failed"
        self.job.save(update_fields=["status"])
        self.assertIn("Failed", self.summary()["progress"]["label"])

    def test_success_without_reports_and_marker_jobs(self):
        self.job.status = "succeeded"
        self.job.save(update_fields=["status"])
        self.assertEqual(self.summary()["progress"]["percent"], 100)
        self.job.operation = "markers"
        self.job.save(update_fields=["operation"])
        self.add("updating map 'test-map': 20% (ETA: 1 minute)\n")
        self.assertIsNone(self.summary()["progress"]["percent"])

    def test_legacy_logs_are_backfilled_once_and_not_reloaded_each_poll(self):
        RenderLogChunk.objects.bulk_create([
            RenderLogChunk(job=self.job, stream="stdout", origin="legacy", content="updating map 'test-map': 3"),
            RenderLogChunk(job=self.job, stream="stdout", origin="legacy", content="5% (ETA: 2 min)\n"),
        ])
        self.assertEqual(self.summary()["progress"]["percent"], 35)
        with self.assertNumQueries(1):
            public_summary(self.job)

    def test_job_page_has_three_views_without_embedding_full_output(self):
        self.add("\n".join(f"output-{index}" for index in range(100)) + "\n")
        response = self.client.get(reverse("render_job_detail", args=[self.job.pk]))
        for mode in ("preview", "scroll", "expand"):
            self.assertContains(response, f'data-output-mode="{mode}"')
        self.assertContains(response, "output-0")
        self.assertContains(response, "output-99")
        self.assertNotContains(response, "output-50")
        self.assertNotContains(response, 'id="job-log-chunks"')

    def test_status_can_deliver_summary_without_raw_logs(self):
        self.add("updating map 'test-map': 10% (ETA: 2 minutes)\n")
        response = self.client.get(reverse("render_job_status", args=[self.job.pk]), {"include_logs": "0"})
        self.assertEqual(response.json()["logs"], [])
        self.assertEqual(response.json()["summary"]["progress"]["percent"], 10)

    def test_output_windows_are_bounded_and_cursors_are_stream_scoped(self):
        rows = [self.add("x" * 60000 + "\n") for _ in range(8)]
        other = self.add("private stderr line", stream="stderr")
        url = reverse("render_job_logs", args=[self.job.pk])
        response = self.client.get(url).json()
        self.assertEqual(len(response["chunks"]), 4)
        self.assertTrue(response["has_older"])
        self.assertFalse(response["has_newer"])
        self.assertEqual(response["pagination"], {"page": 2, "total_pages": 2})
        self.assertNotIn(other.pk, [row["id"] for row in response["chunks"]])
        previous = self.client.get(url, {"before": response["first_id"]}).json()
        self.assertEqual([row["id"] for row in previous["chunks"]], [row.pk for row in rows[:4]])
        self.assertTrue(previous["has_newer"])
        self.assertEqual(self.client.get(url, {"after": rows[-1].pk}).json()["chunks"], [])
        for parameters in ({"stream": "other"}, {"after": "bad"}, {"after": -1}, {"after": 1, "before": 2}):
            self.assertEqual(self.client.get(url, parameters).status_code, 400)

    def test_numbered_pages_stay_stable_when_new_output_creates_another_page(self):
        rows = [self.add("x" * 60000 + "\n") for _ in range(8)]
        url = reverse("render_job_logs", args=[self.job.pk])
        first = self.client.get(url, {"page": 1}).json()
        self.assertEqual(first["pagination"], {"page": 1, "total_pages": 2})
        self.assertEqual([row["id"] for row in first["chunks"]], [item.pk for item in rows[:4]])
        added = self.add("x" * 60000 + "\n")
        latest = self.client.get(url, {"page": "latest"}).json()
        self.assertEqual(latest["pagination"], {"page": 3, "total_pages": 3})
        self.assertEqual([row["id"] for row in latest["chunks"]], [added.pk])
        unchanged = self.client.get(url, {"page": 1}).json()
        self.assertEqual(unchanged["chunks"], first["chunks"])
        middle = self.client.get(url, {"page": 2}).json()
        self.assertEqual([row["id"] for row in middle["chunks"]], [item.pk for item in rows[4:]])
        status = self.client.get(reverse("render_job_status", args=[self.job.pk]), {"include_logs": "0", "output_stream": "stdout"}).json()
        self.assertEqual(status["output_paging"]["total_pages"], 3)
        self.assertEqual(status["logs"], [])
        for params in ({"page": 0}, {"page": -1}, {"page": "bad"}, {"page": 1, "after": 1}):
            self.assertEqual(self.client.get(url, params).status_code, 400)

    def test_page_sizes_count_utf8_bytes_and_honor_chunk_limit(self):
        for _ in range(5):
            self.add("é" * 60000 + "\n")
        url = reverse("render_job_logs", args=[self.job.pk])
        data = self.client.get(url).json()
        self.assertEqual(data["pagination"], {"page": 3, "total_pages": 3})
        empty = RenderJob.objects.create(render=self.render, status="running")
        RenderLogChunk.objects.bulk_create([RenderLogChunk(job=empty, stream="stderr", content="x") for _ in range(1001)])
        data = self.client.get(reverse("render_job_logs", args=[empty.pk]), {"stream": "stderr"}).json()
        self.assertEqual(data["pagination"], {"page": 2, "total_pages": 2})
        self.assertEqual(len(data["chunks"]), 1)
        no_output = self.client.get(reverse("render_job_logs", args=[empty.pk])).json()
        self.assertEqual(no_output["pagination"], {"page": 0, "total_pages": 0})

    def test_other_project_cannot_access_output_and_readers_cannot_control_job(self):
        reader = User.objects.create_user("log-reader")
        ProjectMembership.objects.create(user=reader, project=self.project, role=ProjectMembership.Role.PROJECT_USER)
        self.client.force_login(reader)
        url = reverse("render_job_logs", args=[self.job.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        payload = self.client.get(reverse("render_job_status", args=[self.job.pk])).json()
        self.assertFalse(payload["can_stop"])
        self.client.force_login(User.objects.create_user("log-outsider"))
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_log_html_is_escaped_and_origin_is_preserved(self):
        row = self.add('<script>alert("test")</script>', origin="panel")
        response = self.client.get(reverse("render_job_detail", args=[self.job.pk]))
        self.assertNotContains(response, '<script>alert("test")</script>')
        self.assertContains(response, "&lt;script&gt;")
        data = self.client.get(reverse("render_job_logs", args=[self.job.pk])).json()
        self.assertEqual(data["chunks"][0]["origin"], "panel")
        self.assertEqual(data["chunks"][0]["content"], row.content)
