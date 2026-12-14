import json
from django.test import TestCase
from django.urls import reverse
from unittest.mock import patch

from ..deferred import complete_run, handle_deferred_block, parse_deferred_tasks
from ..models import AgentRun, DeferredTask, RunEvent, Task, TaskLink
from ..recommendations import final_agent_report


def block(tasks):
    return "FLAMETHROWER_DEFERRED_TASKS\n" + json.dumps({"tasks": tasks}) + "\nEND_FLAMETHROWER_DEFERRED_TASKS"


class DeferredTaskTests(TestCase):
    def setUp(self):
        self.source = Task.objects.create(title="Source", request="Approved request")
        self.run = AgentRun.objects.create(
            task=self.source, stage=Task.Stage.REVIEW, task_version=0,
            request_snapshot="Approved request", plan_snapshot="Plan", status=AgentRun.Status.RUNNING,
        )

    def report(self, text):
        RunEvent.objects.create(run=self.run, kind="message", content=text)

    def test_run_activity_marks_executing_deferred_task(self):
        draft = Task.objects.create(title="Draft", request="r")
        DeferredTask.objects.create(source_run=self.run, source_task=self.source, task=draft, position=0)
        AgentRun.objects.create(
            task=draft, task_version=0, status=AgentRun.Status.RUNNING,
            request_snapshot="r", plan_snapshot="p",
        )
        page = self.client.get(reverse("run_activity", args=[self.source.pk, self.run.pk]))
        self.assertContains(page, 'class="status-dot status-dot-green task-executing-dot"', count=1)
        AgentRun.objects.filter(pk=self.run.pk).update(status=AgentRun.Status.COMPLETED)
        page = self.client.get(reverse("run_activity", args=[self.source.pk, self.run.pk]))
        self.assertContains(page, 'id="session-activity-page" data-active="true"')

    def test_completed_run_creates_linked_draft_with_provenance(self):
        text = block([{"title": " Later task ", "request": " Fix this separately. "}])
        self.report("Review finished.\n\n" + text)
        complete_run(self.run.pk, "end_turn")
        generated = DeferredTask.objects.select_related("task").get()
        child = generated.task
        self.assertEqual((child.title, child.request), ("Later task", "Fix this separately."))
        self.assertEqual((child.approval_state, child.stage), (Task.ApprovalState.DRAFT, Task.Stage.DRAFT))
        self.assertEqual(child.status, Task.Status.NON_ACCEPTED)
        self.assertEqual(child.relates_indexing, Task.IndexingStatus.PENDING)
        self.assertEqual((generated.source_run_id, generated.position), (self.run.pk, 0))
        link = TaskLink.objects.get()
        self.assertEqual((link.source_id, link.target_id, link.link_type.name), (self.source.pk, child.pk, "Relates"))
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AgentRun.Status.COMPLETED)

    def test_gate_block_remains_compatible_with_deferred_report(self):
        gate = {
            "result": "passed", "recommendation": "advance", "summary": "Looks good",
            "evidence": "Tests passed", "untested": "None", "reason": "Checks completed",
        }
        text = block([{"title": "Later", "request": "Separate work"}]) + (
                "\n\nFLAMETHROWER_GATE_RECOMMENDATION\n" + json.dumps(gate) + "\nEND_FLAMETHROWER_GATE_RECOMMENDATION"
        )
        self.report(text[:40])
        self.report(text[40:])
        self.assertEqual(final_agent_report(list(self.run.events.all()))["recommendation"], gate)
        complete_run(self.run.pk, "end_turn")
        self.assertEqual(DeferredTask.objects.count(), 1)

    def test_malformed_report_creates_nothing_and_pauses_automation(self):
        self.report(block([{"title": "Valid", "request": "Valid"}, {"title": "", "request": "Invalid"}]))
        complete_run(self.run.pk, "end_turn")
        self.run.refresh_from_db()
        self.source.refresh_from_db()
        self.assertEqual(self.run.status, AgentRun.Status.COMPLETED)
        self.assertTrue(self.run.deferred_tasks_warning)
        self.assertIn("Deferred-task report is invalid", self.source.automatic_pause_reason)
        self.assertFalse(DeferredTask.objects.exists())
        self.assertFalse(TaskLink.objects.exists())

    def test_parser_rejects_misplaced_duplicate_and_invalid_blocks(self):
        valid = block([{"title": "t", "request": "r"}])
        for text in (valid + "\nextra", valid + "\n" + valid, "FLAMETHROWER_DEFERRED_TASKS\n{bad}\nEND_FLAMETHROWER_DEFERRED_TASKS",
                     block([{"title": "t", "request": "r"}] * 21)):
            with self.subTest(text=text):
                tasks, warning = parse_deferred_tasks(text)
                self.assertEqual(tasks, [])
                self.assertTrue(warning)
        self.assertEqual(parse_deferred_tasks("No deferred work."), ([], ""))

    def test_prose_mentions_are_not_deferred_task_markers(self):
        self.assertEqual(parse_deferred_tasks("The `FLAMETHROWER_DEFERRED_TASKS` marker is optional."), ([], ""))
        text = "Mention `END_FLAMETHROWER_DEFERRED_TASKS`.\n" + block([{"title": "Later", "request": "Separate work"}])
        self.assertEqual(parse_deferred_tasks(text), ([("Later", "Separate work", "related")], ""))

    def test_in_turn_prerequisite_is_rejected_atomically_while_work_is_running(self):
        self.source.stage = Task.Stage.REVIEW
        self.source.save(update_fields=["stage"])
        text = block([
            {"title": "Prerequisite", "request": "Needed first", "relationship": "prerequisite"},
            {"title": "Follow-up", "request": "Needed later", "relationship": "follow_up"},
        ])
        result = handle_deferred_block(self.run.pk, text)
        self.assertIn("Stop the dependent task", result)
        self.assertFalse(DeferredTask.objects.exists())
        self.assertFalse(TaskLink.objects.exists())
        self.assertTrue(self.run.events.filter(kind="task protocol").exists())

    def test_in_turn_follow_up_is_saved_with_correct_direction(self):
        self.source.stage = Task.Stage.REVIEW
        self.source.save(update_fields=["stage"])
        text = block([{"title": "Follow-up", "request": "Needed later", "relationship": "follow_up"}])
        result = handle_deferred_block(self.run.pk, text)
        tasks = list(DeferredTask.objects.select_related("task").order_by("position"))
        self.assertEqual([item.task.title for item in tasks], ["Follow-up"])
        self.assertTrue(TaskLink.objects.filter(
            source=self.source, target=tasks[0].task, link_type__name="Blocks",
        ).exists())
        self.assertIn(f'"taskId": {tasks[0].task_id}', result)
        self.assertTrue(self.run.events.filter(kind="task protocol").exists())
        self.report(block([{"title": "Another", "request": "Later"}]))
        complete_run(self.run.pk, "end_turn")
        self.assertEqual(list(self.run.deferred_tasks.values_list("position", flat=True)), [0, 1])

    def test_in_turn_invalid_and_stale_blocks_do_not_create_tasks(self):
        self.source.stage = Task.Stage.REVIEW
        self.source.save(update_fields=["stage"])
        invalid = block([{"title": "First", "request": "Work", "relationship": "unknown"}])
        self.assertIn("error", handle_deferred_block(self.run.pk, invalid))
        self.assertFalse(DeferredTask.objects.exists())
        self.source.version += 1
        self.source.save(update_fields=["version"])
        with self.assertRaisesMessage(RuntimeError, "no longer current"):
            handle_deferred_block(self.run.pk, block([{"title": "First", "request": "Work"}]))
        self.assertFalse(DeferredTask.objects.exists())

    def test_in_turn_combined_question_and_malformed_block_are_reported(self):
        self.source.stage = Task.Stage.REVIEW
        self.source.save(update_fields=["stage"])
        deferred = block([{"title": "First", "request": "Work"}])
        question = "FLAMETHROWER_QUESTION\nProceed?\nEND_FLAMETHROWER_QUESTION"
        self.assertIn("separate turn", handle_deferred_block(self.run.pk, deferred + "\n" + question))
        self.assertIn("error", handle_deferred_block(self.run.pk, "FLAMETHROWER_DEFERRED_TASKS\n{"))
        self.assertFalse(DeferredTask.objects.exists())

    def test_in_turn_limit_is_across_all_turns(self):
        self.source.stage = Task.Stage.REVIEW
        self.source.save(update_fields=["stage"])
        handle_deferred_block(self.run.pk, block([
            {"title": f"Task {index}", "request": "Work"} for index in range(20)
        ]))
        self.assertIn("at most 20", handle_deferred_block(
            self.run.pk, block([{"title": "Extra", "request": "Work"}]),
        ))
        self.assertEqual(self.run.deferred_tasks.count(), 20)

    def test_in_turn_creation_is_atomic(self):
        self.source.stage = Task.Stage.REVIEW
        self.source.save(update_fields=["stage"])
        with patch("tasks.deferred.TaskLink.objects.create", side_effect=RuntimeError("storage failure")):
            with self.assertRaisesMessage(RuntimeError, "storage failure"):
                handle_deferred_block(self.run.pk, block([{"title": "First", "request": "Work"}]))
        self.assertFalse(DeferredTask.objects.exists())
        self.assertFalse(self.run.events.filter(kind="task protocol").exists())

    def test_cancelled_run_and_reprocessing_do_not_create_tasks(self):
        self.report(block([{"title": "Later", "request": "Separate work"}]))
        AgentRun.objects.filter(pk=self.run.pk).update(cancel_requested=True)
        with self.assertRaises(RuntimeError):
            complete_run(self.run.pk, "end_turn")
        self.assertFalse(DeferredTask.objects.exists())
        AgentRun.objects.filter(pk=self.run.pk).update(cancel_requested=False)
        complete_run(self.run.pk, "end_turn")
        with self.assertRaises(RuntimeError):
            complete_run(self.run.pk, "end_turn")
        self.assertEqual(DeferredTask.objects.count(), 1)

    def test_creation_error_rolls_back_completion_and_all_tasks(self):
        self.report(block([{"title": "Later", "request": "Separate work"}]))
        with patch("tasks.deferred.TaskLink.objects.create", side_effect=RuntimeError("storage failure")):
            with self.assertRaisesMessage(RuntimeError, "storage failure"):
                complete_run(self.run.pk, "end_turn")
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AgentRun.Status.RUNNING)
        self.assertEqual(Task.objects.count(), 1)
        self.assertFalse(DeferredTask.objects.exists())
