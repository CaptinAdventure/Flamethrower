import json
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from ..agent_prompts import build_initial_prompt
from ..developer_progress import END, START, developer_progress, parse_progress
from ..models import AgentQuestion, AgentRun, PermissionRequest, RunEvent, Task


def block(percent, step):
    return f"{START}\n{json.dumps({'percent': percent, 'step': step})}\n{END}\n"


class ProgressParserTests(SimpleTestCase):
    def test_latest_valid_report_and_boundaries(self):
        text = "\n".join([
            block(0, "Start"), block(100, 'Testing "quotes" and\nlines'),
            f'{START}\n{{"percent": 101, "step": "invalid"}}\n{END}',
            f'{START}\n{{"percent": 50, "step": "unfinished"}}',
        ])
        self.assertEqual(parse_progress(text)[0], {"percent": 100, "step": 'Testing "quotes" and\nlines'})

    def test_invalid_blocks_and_nested_start_do_not_hide_later_reports(self):
        invalid = [
            '{"percent":true,"step":"bad"}', '{"percent":-1,"step":"bad"}',
            '{"percent":1.5,"step":"bad"}', '{"percent":1,"step":"  "}',
            '{"percent":1,"step":1}', '{"percent":1}', '[]', '{bad',
            '{"percent":1,"step":"\\ud800"}', '{"percent":1,"step":"ok","extra":NaN}',
            json.dumps({"percent": 1, "step": "x" * 201}),
        ]
        for value in invalid:
            with self.subTest(value=value):
                self.assertIsNone(parse_progress(f"{START}\n{value}\n{END}\n"))
        self.assertEqual(parse_progress(f"{START}\ninvalid\n{block(42, 'Recover')}")[0]["percent"], 42)
        self.assertIsNone(parse_progress(f"prefix {block(10, 'Not a marker')}"))
        self.assertIsNone(parse_progress(f"{block(10, 'Not a complete marker').rstrip()}_suffix\n"))

    def test_report_survives_following_chunk_at_every_split(self):
        report = block(60, "Working")
        for split in range(1, len(report)):
            with self.subTest(split=split):
                text = report + "following text"
                chunks = (text[:split], text[split:len(report)], text[len(report):])
                result = parse_progress("".join(chunks))
                self.assertEqual(result[0], {"percent": 60, "step": "Working"})

    def test_markers_require_line_boundaries_even_at_chunk_boundaries(self):
        report = block(60, "Working")
        for prefix, suffix in (("FLAME", ""), ("", "suffix"), ("", "_suffix")):
            with self.subTest(prefix=prefix, suffix=suffix):
                marker_end = report.index(END) + len(END)
                chunks = (prefix, report[:marker_end], suffix, report[marker_end:])
                self.assertIsNone(parse_progress("".join(chunks)))
        self.assertIsNone(parse_progress(report.rstrip("\n")))
        self.assertEqual(parse_progress(report.replace("\n", "\r\n"))[0]["percent"], 60)
        self.assertIsNone(parse_progress(report.replace(f"{START}\n", START, 1)))
        self.assertIsNone(parse_progress(report.replace(f"\n{END}", END, 1)))

    def test_newline_terminates_report_before_following_chunks(self):
        report = block(60, "Working")
        for following in ("_Running tests_", "following text", START):
            with self.subTest(following=following):
                chunks = (report[:-1], "\n", following)
                self.assertEqual(parse_progress("".join(chunks))[0]["percent"], 60)

    def test_marker_text_split_across_chunks_inside_step_is_not_a_delimiter(self):
        step = f"Quoted {END} and {START} in the step"
        report = block(60, step)
        embedded_end = report.index(END)
        embedded_start = report.index(START, len(START))
        chunks = (report[:embedded_end + 5], report[embedded_end + 5:embedded_start + 7],
                  report[embedded_start + 7:])
        result = parse_progress("".join(chunks))
        self.assertEqual(result[0], {"percent": 60, "step": step})


class DeveloperProgressTests(TestCase):
    def setUp(self):
        self.epic = Task.objects.create(
            kind=Task.Kind.EPIC, title="Epic", request="r", stage=Task.Stage.IMPLEMENTATION,
        )
        self.task = Task.objects.create(
            parent=self.epic, title="Child", request="r", plan="p", stage=Task.Stage.DEVELOPER,
            approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        self.run = self.make_run(self.task)

    def make_run(self, task, **kwargs):
        values = {
            "task": task, "stage": Task.Stage.DEVELOPER, "task_version": task.version,
            "work_cycle": task.work_cycle, "request_snapshot": "r", "plan_snapshot": "p",
            "status": AgentRun.Status.RUNNING,
        }
        values.update(kwargs)
        return AgentRun.objects.create(**values)

    def emit(self, run, text, kind="message"):
        return RunEvent.objects.create(run=run, kind=kind, content=text)

    def test_prompt_requests_progress_without_replacing_completion(self):
        prompt = build_initial_prompt(self.run)
        self.assertIn(START, prompt)
        self.assertIn(END, prompt)
        self.assertIn("meaningful milestones", prompt)
        self.assertIn("markers on separate lines, with surrounding newlines", prompt)
        self.assertTrue(prompt.endswith("FLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE"))

    def test_split_chunks_retries_latest_event_and_version_cycle(self):
        first = block(0, "Starting")
        for chunk in (first[:12], first[12:35], first[35:-7], first[-7:]):
            self.emit(self.run, chunk)
        self.assertEqual(developer_progress([self.task])[self.task.pk]["percent"], 0)
        retry = self.make_run(self.task)
        self.emit(retry, block(50, "Retry"))
        self.assertEqual(developer_progress([self.task])[self.task.pk]["step"], "Retry")
        self.emit(retry, block(101, "Invalid"))
        self.emit(retry, f"{START}\n{{")
        self.emit(self.run, block(75, "Later event"))
        self.assertEqual(developer_progress([self.task])[self.task.pk]["step"], "Later event")
        self.emit(retry, block(100, "Last"), kind="thought")
        self.assertEqual(developer_progress([self.task])[self.task.pk]["percent"], 75)
        self.task.version += 1
        self.task.save(update_fields=["version"])
        self.assertEqual(developer_progress([self.task]), {})
        current = self.make_run(self.task)
        self.emit(current, block(100, "Current version"))
        self.assertEqual(developer_progress([self.task])[self.task.pk]["percent"], 100)
        self.task.work_cycle += 1
        self.task.save(update_fields=["work_cycle"])
        self.assertEqual(developer_progress([self.task]), {})
        self.emit(self.make_run(self.task), block(1, "New cycle"))
        self.assertEqual(developer_progress([self.task])[self.task.pk]["step"], "New cycle")

    def test_detail_and_epic_display_and_live_changes(self):
        self.emit(self.run, block(0, 'Inspecting <code> & "quotes"'))
        for task in (self.task, self.epic):
            page = self.client.get(reverse("task_detail", args=[task.pk]))
            self.assertContains(page, 'aria-label="Estimated developer progress"')
            self.assertContains(page, 'value="0"')
            self.assertContains(page, "Inspecting &lt;code&gt; &amp; &quot;quotes&quot;")
            self.assertTrue(page.context["should_poll"])
        self.emit(self.run, block(100, "Valid but not completion"))
        for task in (self.task, self.epic):
            page = self.client.get(reverse("task_detail", args=[task.pk]))
            self.assertContains(page, 'value="100"')
            self.assertContains(page, "Valid but not completion")
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AgentRun.Status.RUNNING)
        self.task.stage = Task.Stage.TESTING
        self.task.save(update_fields=["stage"])
        self.assertNotContains(self.client.get(reverse("task_detail", args=[self.epic.pk])), 'aria-label="Estimated developer progress"')

    def test_completed_report_survives_later_chunks_in_both_views(self):
        report = block(30, "First report")
        for chunk in (report[:10], report[10:-5], report[-5:]):
            self.emit(self.run, chunk)
        urls = [reverse("task_detail", args=[task.pk]) for task in (self.task, self.epic)]
        for url in urls:
            self.assertContains(self.client.get(url), "First report")

        self.emit(self.run, "Continuing without a leading newline.")
        for url in urls:
            self.assertContains(self.client.get(url), "First report")

        later = block(70, "Later report")
        self.emit(self.run, "\n")
        for chunk in (later[:8], later[8:-4], later[-4:]):
            self.emit(self.run, chunk)
        self.emit(self.run, "_Running tests_")
        self.emit(self.run, block(101, "Invalid later report"))
        self.emit(self.run, f"{START}\n{{")
        for url in urls:
            page = self.client.get(url)
            self.assertContains(page, 'value="70"')
            self.assertContains(page, "Later report")
            self.assertNotContains(page, "First report")

    def test_latest_report_uses_terminating_newline_event_across_retries(self):
        report = block(60, "Completed later")
        self.emit(self.run, report[:-1])
        retry = self.make_run(self.task)
        self.emit(retry, block(30, "Completed earlier"))
        self.assertEqual(developer_progress([self.task])[self.task.pk]["percent"], 30)
        self.emit(self.run, "\n")
        self.assertEqual(developer_progress([self.task])[self.task.pk]["percent"], 60)

    def test_malformed_markers_split_across_chunks_are_not_displayed(self):
        report = block(60, "Malformed")
        end = report.index(END) + len(END)
        urls = [reverse("task_detail", args=[task.pk]) for task in (self.task, self.epic)]
        for chunks in (("FLAME", report), (report[:end], "suffix", report[end:]),
                       (report[:end], "_suffix", report[end:])):
            with self.subTest(chunks=chunks):
                self.run.events.all().delete()
                for chunk in chunks:
                    self.emit(self.run, chunk)
                for url in urls:
                    self.assertNotContains(self.client.get(url), "Malformed")

    def test_both_views_wait_for_terminating_newline(self):
        report = block(60, "Framed report")
        urls = [reverse("task_detail", args=[task.pk]) for task in (self.task, self.epic)]
        self.emit(self.run, report[:-1])
        for url in urls:
            self.assertNotContains(self.client.get(url), "Framed report")
        self.emit(self.run, "\n")
        self.emit(self.run, "_Running tests_")
        for url in urls:
            self.assertContains(self.client.get(url), "Framed report")

    def test_separate_messages_without_newlines_show_latest_progress(self):
        self.emit(self.run, "Warning without a trailing newline.")
        self.emit(self.run, "Thinking", kind="thought")
        for chunk in (block(0, "Starting")[:15], block(0, "Starting")[15:].rstrip("\n")):
            self.emit(self.run, chunk)
        self.emit(self.run, "Tool call", kind="tool")
        self.emit(self.run, "Normal message without a trailing newline.")
        self.emit(self.run, "More thinking", kind="thought")
        report = block(70, "Running build").rstrip("\n")
        for chunk in (report[:10], report[10:-5], report[-5:]):
            self.emit(self.run, chunk)
        self.emit(self.run, "Build tool", kind="tool")
        self.emit(self.run, "Following message")
        for task in (self.task, self.epic):
            page = self.client.get(reverse("task_detail", args=[task.pk]))
            self.assertContains(page, 'value="70"')
            self.assertContains(page, "Running build")

    def test_report_split_by_other_events_still_uses_chunk_stream(self):
        report = block(55, "Cross-event report")
        self.emit(self.run, report[:20])
        self.emit(self.run, "Thinking", kind="thought")
        self.emit(self.run, report[20:])
        self.assertEqual(developer_progress([self.task])[self.task.pk]["percent"], 55)

    def test_action_priority_and_active_run_restrictions(self):
        self.emit(self.run, block(45, "Building"))
        url = reverse("task_detail", args=[self.task.pk])
        self.assertContains(self.client.get(url), "Building")
        permission = PermissionRequest.objects.create(run=self.run, tool_call={"title": "Permission"}, options=[])
        page = self.client.get(url)
        self.assertContains(page, "Permission actions")
        self.assertNotContains(page, "Building")
        question = AgentQuestion.objects.create(
            run=self.run, message="Question",
            schema={"type": "object", "properties": {"answer": {"type": "string"}}}, source="turn",
        )
        page = self.client.get(url)
        self.assertContains(page, "Agent needs your answer")
        self.assertNotContains(page, "Building")
        self.run.status = AgentRun.Status.PENDING
        self.run.save(update_fields=["status"])
        self.assertNotContains(self.client.get(url), "Building")
        self.run.cancel_requested = True
        self.run.save(update_fields=["cancel_requested"])
        page = self.client.get(url)
        self.assertContains(page, "Cancellation requested")
        self.assertNotContains(page, "Building")
        question.delete()
        permission.delete()
        self.run.cancel_requested = False
        self.run.status = AgentRun.Status.COMPLETED
        self.run.save(update_fields=["cancel_requested", "status"])
        self.assertNotContains(self.client.get(url), 'aria-label="Estimated developer progress"')

    def test_no_report_and_stale_active_run_are_not_displayed(self):
        url = reverse("task_detail", args=[self.task.pk])
        self.assertNotContains(self.client.get(url), 'aria-label="Estimated developer progress"')
        self.emit(self.run, block(50, "Old version"))
        self.task.version += 1
        self.task.save(update_fields=["version"])
        self.assertNotContains(self.client.get(url), 'aria-label="Estimated developer progress"')
        self.assertNotContains(
            self.client.get(reverse("task_detail", args=[self.epic.pk])),
            'aria-label="Estimated developer progress"',
        )

    def test_child_reports_are_read_in_one_batch(self):
        self.emit(self.run, block(10, "One"))
        for index in range(4):
            child = Task.objects.create(parent=self.epic, title=f"Child {index}", request="r", stage=Task.Stage.DEVELOPER)
            self.emit(self.make_run(child), block(20, f"Step {index}"))
        with CaptureQueriesContext(connection) as queries:
            page = self.client.get(reverse("task_detail", args=[self.epic.pk]))
        self.assertContains(page, 'aria-label="Estimated developer progress"', count=5)
        reads = [q["sql"] for q in queries if 'from "tasks_runevent"' in q["sql"].lower()
                 and '"progress_content"' in q["sql"].lower()]
        self.assertEqual(len(reads), 1)
