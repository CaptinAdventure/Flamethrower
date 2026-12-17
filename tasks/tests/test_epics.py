import json
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from unittest.mock import patch

from .fake_worker import register_test_presence
from ..agent_scheduler import claim_next_run
from ..architect_tasks import handle_task_block
from ..automation import continue_automatic_task
from ..breakdown import END, START, parse_breakdown
from ..dependencies import execution_block_reason, wake_dependents
from ..models import AcpEndpoint, AgentRun, GateDecision, LinkType, RunEvent, Task, TaskLink


class EpicWorkflowTests(TestCase):
    def setUp(self):
        endpoint = AcpEndpoint.objects.create(name="Worker", worker_id="worker", enabled=True)
        register_test_presence(endpoint)
        discovery = patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
        discovery.start()
        self.addCleanup(discovery.stop)
        self.epic = Task.objects.create(
            kind=Task.Kind.EPIC, title="Epic", request="Change", plan="Design",
            stage=Task.Stage.ARCHITECT, approval_state=Task.ApprovalState.SCOPE_APPROVED,
        )
        self.data = {
            "tasks": [
                {"key": "a", "title": "First", "request": "First scope", "plan": "First plan"},
                {"key": "b", "title": "Second", "request": "Second scope", "plan": "Second plan"},
            ],
            "links": [{"source": "a", "target": "b", "type": "blocks"}],
        }

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_plan_to_approved_breakdown_and_dependencies(self, wake):
        response = self.client.post(reverse("approve_plan", args=[self.epic.pk]), {"version": 0, "stage_version": 0})
        self.assertEqual(response.status_code, 302)
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.stage, Task.Stage.BREAKDOWN)
        run = self.epic.runs.get()
        self.assertEqual(run.stage, Task.Stage.BREAKDOWN)
        self.assertIn("FLAMETHROWER_BREAKDOWN", run.initial_prompt)
        self.assertIn("fewest independently executable, reviewable tasks", run.initial_prompt)
        run.status = AgentRun.Status.COMPLETED
        run.save(update_fields=["status"])
        RunEvent.objects.create(run=run, kind="message", content=f"{START}\n{json.dumps(self.data)}\n{END}")
        self.assertFalse(self.epic.children.exists())
        response = self.client.get(reverse("task_detail", args=[self.epic.pk]))
        self.assertContains(response, "Approve and create tasks")
        self.assertContains(response, "<summary data-breakdown-summary>First</summary>", html=True)
        self.assertContains(response, "<summary data-breakdown-summary>Second</summary>", html=True)
        self.assertContains(response, "First scope")
        self.assertContains(response, "First plan")
        self.assertContains(response, "First (a)")
        self.assertContains(response, "Second (b)")
        self.assertContains(response, "Advanced: add or remove tasks or edit relationships")
        response = self.client.post(reverse("approve_breakdown", args=[self.epic.pk]), {
            "version": self.epic.version, "stage_version": self.epic.stage_version,
            "run_id": run.pk, "breakdown": json.dumps(self.data),
        })
        self.assertEqual(response.status_code, 302)
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.stage, Task.Stage.IMPLEMENTATION)
        first = self.epic.children.get(title="First")
        second = self.epic.children.get(title="Second")
        self.assertEqual(second.approval_state, Task.ApprovalState.PLAN_APPROVED)
        self.assertIn(str(first.pk), execution_block_reason(second))
        first.status = Task.Status.DONE
        first.save(update_fields=["status"])
        self.assertEqual(execution_block_reason(second), "")

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_collapsible_task_edits_are_approved_with_original_links(self, wake):
        self.epic.stage = Task.Stage.BREAKDOWN
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        RunEvent.objects.create(run=run, kind="message", content=f"{START}\n{json.dumps(self.data)}\n{END}")
        values = {
            "version": self.epic.version, "stage_version": self.epic.stage_version, "run_id": run.pk,
            "approval_mode": "details",
            "task_0_title": "Edited first", "task_0_request": "Edited scope", "task_0_plan": "Edited plan",
            "task_1_title": "Second", "task_1_request": "Second scope", "task_1_plan": "Second plan",
        }
        missing = dict(values)
        del missing["task_1_plan"]
        response = self.client.post(reverse("approve_breakdown", args=[self.epic.pk]), missing)
        self.assertContains(response, "A task field is missing", status_code=400)
        self.assertFalse(self.epic.children.exists())
        response = self.client.post(reverse("approve_breakdown", args=[self.epic.pk]), values)
        self.assertEqual(response.status_code, 302)
        first = self.epic.children.get(title="Edited first")
        second = self.epic.children.get(title="Second")
        self.assertEqual(first.request, "Edited scope")
        self.assertIn("Edited plan", first.plan)
        self.assertTrue(TaskLink.objects.filter(source=first, target=second, link_type__is_dependency=True).exists())

    def test_breakdown_preview_escapes_task_content(self):
        self.epic.stage = Task.Stage.BREAKDOWN
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        self.data["tasks"][0].update(title="<script>title</script>", request="</textarea><script>bad</script>")
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        RunEvent.objects.create(run=run, kind="message", content=f"{START}\n{json.dumps(self.data)}\n{END}")
        response = self.client.get(reverse("task_detail", args=[self.epic.pk]))
        self.assertContains(response, "&lt;script&gt;title&lt;/script&gt;")
        self.assertContains(response, "&lt;/textarea&gt;&lt;script&gt;bad&lt;/script&gt;")
        self.assertNotContains(response, "<script>title</script>")

    def test_rejects_bad_breakdown(self):
        self.data["links"][0]["target"] = "missing"
        _, error = parse_breakdown(f"{START}\n{json.dumps(self.data)}\n{END}")
        self.assertIn("unknown", error)

    def test_epic_tasks_use_linked_task_rows_and_show_blockers(self):
        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        first = Task.objects.create(title="First child", request="First scope", parent=self.epic)
        second = Task.objects.create(title="Second child", request="Second scope", parent=self.epic)
        TaskLink.objects.create(source=first, target=second, link_type=LinkType.objects.get(is_dependency=True))
        response = self.client.get(reverse("task_detail", args=[self.epic.pk]))
        self.assertContains(response, 'aria-label="Epic tasks"')
        self.assertContains(response, f'title="#{first.pk} First child" data-task-preview-trigger')
        self.assertContains(response, "summary-task-row")
        self.assertContains(response, f"Waiting for prerequisites: #{first.pk}")
        self.assertContains(response, "0 done, 0 abandoned / 2 tasks")
        child_page = self.client.get(reverse("task_detail", args=[first.pk]))
        self.assertContains(child_page, f'← <a href="{reverse("task_detail", args=[self.epic.pk])}" class="hide-popover">#{self.epic.pk} Epic</a>', html=False)

    def test_implementation_groups_children_into_status_swimlanes(self):
        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        prerequisite = Task.objects.create(title="Prerequisite", request="r", parent=self.epic, stage=Task.Stage.DEVELOPER)
        waiting = Task.objects.create(title="Waiting child", request="r", parent=self.epic, stage=Task.Stage.DEVELOPER)
        TaskLink.objects.create(source=prerequisite, target=waiting, link_type=LinkType.objects.get(is_dependency=True))
        Task.objects.create(title="Planning child", request="r", parent=self.epic, stage=Task.Stage.ARCHITECT)
        Task.objects.create(title="Testing child", request="r", parent=self.epic, stage=Task.Stage.TESTING)
        Task.objects.create(title="Done child", request="r", parent=self.epic, stage=Task.Stage.FINISHED, status=Task.Status.DONE)
        AgentRun.objects.create(
            task=prerequisite, stage=Task.Stage.DEVELOPER, task_version=prerequisite.version,
            request_snapshot="r", plan_snapshot="", status=AgentRun.Status.WAITING_ANSWER,
        )

        response = self.client.get(reverse("task_detail", args=[self.epic.pk]))

        lanes = {lane["key"]: [item["task"].title for item in lane["children"]] for lane in response.context["epic_swimlanes"]}
        self.assertEqual(lanes, {
            "waiting": ["Waiting child"], "planning": ["Planning child"], "development": ["Prerequisite"],
            "testing": ["Testing child"], "done": ["Done child"],
        })
        self.assertContains(response, 'class="swimlane-card needs-attention running"')
        self.assertContains(response, "Answer required")
        self.assertTrue(response.context["should_poll"])

    def test_epic_board_and_detail_sections_are_in_their_tabs(self):
        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.save(update_fields=["stage"])
        Task.objects.create(title="Child", request="r", parent=self.epic)
        AgentRun.objects.create(task=self.epic, stage=Task.Stage.IMPLEMENTATION, task_version=self.epic.version,
                                request_snapshot="r", plan_snapshot="", status=AgentRun.Status.RUNNING)
        response = self.client.get(reverse("task_detail", args=[self.epic.pk]))
        html = response.content.decode()
        overview = html.split('id="overview" data-task-tab-panel', 1)[1].split('id="history" data-task-tab-panel', 1)[0]
        history = html.split('id="history" data-task-tab-panel', 1)[1].split('id="links" data-task-tab-panel', 1)[0]
        links = html.split('id="links" data-task-tab-panel', 1)[1].split('id="conversation" data-task-tab-panel', 1)[0]
        self.assertIn('id="epic-board"', overview)
        self.assertIn("Child", overview)
        self.assertNotIn('id="epic-tasks"', overview)
        self.assertIn('id="epic-tasks"', links)
        self.assertIn('id="task-suggestions"', links)
        self.assertIn('id="task-links"', links)
        self.assertIn("Run history", history)
        self.assertIn("Decision history", history)
        self.assertIn("Gate history", history)
        self.assertIn("External work", history)
        self.assertNotIn('id="epic-board"', history)
        self.assertEqual(html.count('aria-label="Epic tasks by status"'), 1)

    def test_epic_progress_is_only_visible_during_implementation(self):
        for stage in (Task.Stage.DRAFT, Task.Stage.ARCHITECT, Task.Stage.BREAKDOWN,
                      Task.Stage.IMPLEMENTATION, Task.Stage.TESTING, Task.Stage.REVIEW, Task.Stage.FINISHED):
            with self.subTest(stage=stage):
                self.epic.stage = stage
                self.epic.status = Task.Status.DONE if stage == Task.Stage.FINISHED else Task.Status.READY
                self.epic.save(update_fields=["stage", "status"])
                response = self.client.get(reverse("task_detail", args=[self.epic.pk]))
                if stage == Task.Stage.IMPLEMENTATION:
                    self.assertContains(response, 'id="epic-board"')
                    self.assertContains(response, "<h2>Epic progress</h2>", html=True)
                    self.assertContains(response, 'aria-label="Epic tasks by status"')
                else:
                    self.assertNotContains(response, 'id="epic-board"')
                    self.assertNotContains(response, "<h2>Epic progress</h2>", html=True)
                    self.assertNotContains(response, 'aria-label="Epic tasks by status"')

    def test_epic_revision_controls_require_an_approved_ready_execution_stage(self):
        cases = [
            (Task.ApprovalState.DRAFT, Task.Stage.DRAFT, Task.Status.READY, False),
            (Task.ApprovalState.SCOPE_APPROVED, Task.Stage.ARCHITECT, Task.Status.READY, False),
            (Task.ApprovalState.PLAN_APPROVED, Task.Stage.BREAKDOWN, Task.Status.READY, False),
            (Task.ApprovalState.PLAN_APPROVED, Task.Stage.IMPLEMENTATION, Task.Status.READY, True),
            (Task.ApprovalState.PLAN_APPROVED, Task.Stage.TESTING, Task.Status.READY, True),
            (Task.ApprovalState.PLAN_APPROVED, Task.Stage.REVIEW, Task.Status.READY, True),
            (Task.ApprovalState.PLAN_APPROVED, Task.Stage.IMPLEMENTATION, Task.Status.BLOCKED, False),
            (Task.ApprovalState.PLAN_APPROVED, Task.Stage.IMPLEMENTATION, Task.Status.ABANDONED, False),
            (Task.ApprovalState.PLAN_APPROVED, Task.Stage.FINISHED, Task.Status.DONE, False),
        ]
        for approval_state, stage, status, visible in cases:
            with self.subTest(approval_state=approval_state, stage=stage, status=status):
                Task.objects.filter(pk=self.epic.pk).update(
                    approval_state=approval_state, stage=stage, status=status,
                )
                page = self.client.get(reverse("task_detail", args=[self.epic.pk]))
                assertion = self.assertContains if visible else self.assertNotContains
                assertion(page, "data-epic-reconcile")
                assertion(page, "data-epic-revise-plan")

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_revise_plan_returns_epic_to_architect_and_pauses_children(self, wake):
        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        open_child = Task.objects.create(title="Open", request="r", parent=self.epic, stage=Task.Stage.DEVELOPER)
        done_child = Task.objects.create(title="Done", request="r", parent=self.epic, status=Task.Status.DONE)
        detail = self.client.get(reverse("task_detail", args=[self.epic.pk]))
        self.assertContains(detail, "data-epic-revise-plan")
        tokens = {"version": self.epic.version, "stage_version": self.epic.stage_version}

        running = AgentRun.objects.create(
            task=open_child, stage=Task.Stage.DEVELOPER, task_version=open_child.version,
            request_snapshot="r", plan_snapshot="", status=AgentRun.Status.RUNNING,
        )
        response = self.client.post(reverse("revise_plan", args=[self.epic.pk]), tokens)
        self.assertEqual(response.status_code, 409)
        running.status = AgentRun.Status.COMPLETED
        running.save()

        response = self.client.post(reverse("revise_plan", args=[self.epic.pk]), {**tokens, "feedback": "Heartbeat is v3 now"})
        self.assertEqual(response.status_code, 302)
        self.epic.refresh_from_db()
        open_child.refresh_from_db()
        done_child.refresh_from_db()
        self.assertEqual((self.epic.approval_state, self.epic.stage), (Task.ApprovalState.SCOPE_APPROVED, Task.Stage.ARCHITECT))
        self.assertEqual(self.epic.plan, "Design")
        self.assertIn("Epic plan changed", open_child.automatic_pause_reason)
        self.assertEqual(done_child.automatic_pause_reason, "")
        run = self.epic.runs.get()
        self.assertEqual(run.stage, Task.Stage.ARCHITECT)
        self.assertIn("Heartbeat is v3 now", run.context_snapshot)
        self.assertEqual(self.client.post(reverse("revise_plan", args=[self.epic.pk]), tokens).status_code, 409)

    def test_descriptive_parent_links_are_rejected_but_dependencies_are_preserved(self):
        parent = Task.objects.create(title="Parent", request="Work")
        child = Task.objects.create(title="Child", request="Work", parent=parent)
        relates = LinkType.objects.get(name="Relates")
        for source, target in ((parent, child), (child, parent)):
            with self.subTest(source=source.pk):
                with self.assertRaisesMessage(ValidationError, "already have a hierarchy relationship"):
                    TaskLink.objects.create(source=source, target=target, link_type=relates)
        response = self.client.post(reverse("add_task_link", args=[parent.pk]), {
            "relation": f"{relates.pk}:out", "target": child.pk,
        })
        self.assertContains(response, "already have a hierarchy relationship", status_code=400)
        link = TaskLink.objects.create(source=parent, target=child, link_type=LinkType.objects.get(is_dependency=True))
        self.assertTrue(TaskLink.objects.filter(pk=link.pk).exists())

    def test_existing_redundant_descriptive_links_are_removed_with_history(self):
        from importlib import import_module
        from types import SimpleNamespace

        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor

        from ..models import TaskLinkEvent

        parent = Task.objects.create(title="Parent", request="Work")
        child = Task.objects.create(title="Child", request="Work", parent=parent)
        other = Task.objects.create(title="Other", request="Work")
        relates = LinkType.objects.get(name="Relates")
        TaskLink.objects.bulk_create([
            TaskLink(source=parent, target=child, link_type=relates),
            TaskLink(source=child, target=parent, link_type=relates),
        ])
        other_link = TaskLink.objects.create(source=parent, target=other, link_type=relates)
        dependency = TaskLink.objects.create(source=parent, target=child, link_type=LinkType.objects.get(is_dependency=True))
        migration = import_module("tasks.migrations.0018_remove_redundant_parent_links")
        historical_apps = MigrationExecutor(connection).loader.project_state().apps
        migration.remove_redundant_links(historical_apps, SimpleNamespace(connection=connection))
        self.assertFalse(TaskLink.objects.filter(link_type=relates, source=parent, target=child).exists())
        self.assertFalse(TaskLink.objects.filter(link_type=relates, source=child, target=parent).exists())
        self.assertTrue(TaskLink.objects.filter(pk=other_link.pk).exists())
        self.assertTrue(TaskLink.objects.filter(pk=dependency.pk).exists())
        self.assertEqual(TaskLinkEvent.objects.filter(action=TaskLinkEvent.Action.UNLINKED).count(), 2)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_breakdown_omits_redundant_parent_links(self, wake):
        self.epic.stage = Task.Stage.BREAKDOWN
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        self.data["links"] = [
            {"source": "a", "target": f"#{self.epic.pk}", "type": "relates"},
            {"source": f"#{self.epic.pk}", "target": "b", "type": "relates"},
            {"source": "a", "target": "b", "type": "relates"},
        ]
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        RunEvent.objects.create(run=run, kind="message", content=f"{START}\n{json.dumps(self.data)}\n{END}")
        response = self.client.post(reverse("approve_breakdown", args=[self.epic.pk]), {
            "version": self.epic.version, "stage_version": self.epic.stage_version,
            "run_id": run.pk, "breakdown": json.dumps(self.data),
        })
        self.assertEqual(response.status_code, 302)
        first, second = self.epic.children.order_by("pk")
        self.assertEqual(TaskLink.objects.count(), 1)
        self.assertTrue(TaskLink.objects.filter(source=first, target=second, link_type__name="Relates").exists())

    def test_breakdown_agent_can_query_but_not_create_links(self):
        self.epic.stage = Task.Stage.BREAKDOWN
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        other = Task.objects.create(title="Other", request="Existing work")
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.RUNNING,
        )
        query = f'FLAMETHROWER_TASKQUERY\n[{{"queryId":{other.pk}}}]\nEND_FLAMETHROWER_TASKQUERY'
        self.assertIn("Existing work", handle_task_block(run.pk, query))
        link = f'FLAMETHROWER_TASKLINK\n[{{"destinationTaskId":{other.pk},"linkType":"relates to"}}]\nEND_FLAMETHROWER_TASKLINK'
        self.assertIn("may not create links", handle_task_block(run.pk, link))
        self.assertFalse(TaskLink.objects.exists())

    def test_dependency_cycles_are_rejected(self):
        first = Task.objects.create(title="First", request="First")
        second = Task.objects.create(title="Second", request="Second")
        blocks = LinkType.objects.get(is_dependency=True)
        TaskLink.objects.create(source=first, target=second, link_type=blocks)
        with self.assertRaises(ValidationError):
            TaskLink.objects.create(source=second, target=first, link_type=blocks)

    def test_unresolved_dependency_cannot_be_added_to_running_work(self):
        source = Task.objects.create(title="Prerequisite", request="Work")
        target = Task.objects.create(title="Target", request="Work")
        blocks = LinkType.objects.get(is_dependency=True)
        run = AgentRun.objects.create(
            task=target, stage=Task.Stage.DEVELOPER, task_version=target.version,
            request_snapshot="Work", plan_snapshot="Plan", status=AgentRun.Status.RUNNING,
        )
        response = self.client.post(reverse("add_task_link", args=[source.pk]), {
            "relation": f"{blocks.pk}:out", "target": target.pk,
        })
        self.assertContains(response, "Stop the dependent task", status_code=400)
        self.assertFalse(TaskLink.objects.exists())
        run.status = AgentRun.Status.INTERRUPTED
        run.save(update_fields=["status"])
        with self.assertRaisesMessage(ValidationError, "Stop the dependent task"):
            TaskLink.objects.create(source=source, target=target, link_type=blocks)
        source.status = Task.Status.DONE
        source.save(update_fields=["status"])
        TaskLink.objects.create(source=source, target=target, link_type=blocks)

    def test_unresolved_dependency_cannot_be_added_to_epic_with_running_child(self):
        source = Task.objects.create(title="Prerequisite", request="Work")
        child = Task.objects.create(title="Child", request="Work", parent=self.epic)
        AgentRun.objects.create(
            task=child, stage=Task.Stage.DEVELOPER, task_version=child.version,
            request_snapshot="Work", plan_snapshot="Plan", status=AgentRun.Status.RUNNING,
        )
        with self.assertRaisesMessage(ValidationError, "Stop the dependent task"):
            TaskLink.objects.create(source=source, target=self.epic, link_type=LinkType.objects.get(is_dependency=True))

    def test_breakdown_rejects_blocking_running_external_task_atomically(self):
        self.epic.stage = Task.Stage.BREAKDOWN
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        target = Task.objects.create(title="Running", request="Work")
        AgentRun.objects.create(
            task=target, stage=Task.Stage.DEVELOPER, task_version=target.version,
            request_snapshot="Work", plan_snapshot="Plan", status=AgentRun.Status.RUNNING,
        )
        self.data["links"] = [{"source": "a", "target": f"#{target.pk}", "type": "blocks"}]
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        RunEvent.objects.create(run=run, kind="message", content=f"{START}\n{json.dumps(self.data)}\n{END}")
        response = self.client.post(reverse("approve_breakdown", args=[self.epic.pk]), {
            "version": self.epic.version, "stage_version": self.epic.stage_version,
            "run_id": run.pk, "breakdown": json.dumps(self.data),
        })
        self.assertContains(response, "Stop the dependent task", status_code=400)
        self.assertFalse(self.epic.children.exists())
        self.assertFalse(TaskLink.objects.exists())

    def test_cross_epic_reconciliation_preserves_shared_links(self):
        from ..breakdown import accept_breakdown

        other = Task.objects.create(kind=Task.Kind.EPIC, title="Other", request="Change", plan="Design")
        for epic in (self.epic, other):
            epic.stage, epic.approval_state = Task.Stage.BREAKDOWN, Task.ApprovalState.PLAN_APPROVED
            epic.save()

        def approve(epic, links):
            epic.refresh_from_db()
            epic.stage = Task.Stage.BREAKDOWN
            epic.save(update_fields=["stage"])
            run = AgentRun.objects.create(
                task=epic, stage=Task.Stage.BREAKDOWN, task_version=epic.version,
                work_cycle=epic.work_cycle, request_snapshot="Change", plan_snapshot="Design",
                status=AgentRun.Status.COMPLETED,
            )
            previous = epic.children.first()
            item = {"key": "a", "title": "Work", "request": "Scope", "plan": "Plan"}
            if previous:
                item["existing_id"] = previous.pk
            accept_breakdown(epic, {"tasks": [item], "links": links}, run)

        links = [{"source": f"#{self.epic.pk}", "target": f"#{other.pk}", "type": "blocks"}]
        approve(self.epic, links)
        approve(other, links)
        link = TaskLink.objects.get(source=self.epic, target=other)
        self.assertEqual(link.breakdown_origins.count(), 2)
        approve(self.epic, [])
        self.assertTrue(TaskLink.objects.filter(pk=link.pk).exists())
        self.assertEqual(link.breakdown_origins.count(), 1)
        approve(other, [])
        self.assertFalse(TaskLink.objects.filter(pk=link.pk).exists())

    def test_breakdown_links_reused_children_by_id(self):
        from ..breakdown import accept_breakdown

        self.epic.stage, self.epic.approval_state = Task.Stage.BREAKDOWN, Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        first, second = (Task.objects.create(title=title, request="Work", parent=self.epic) for title in ("A", "B"))
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        accept_breakdown(self.epic, {
            "tasks": [
                {"key": "a", "existing_id": first.pk, "title": "A", "request": "Work", "plan": "Plan"},
                {"key": "b", "existing_id": second.pk, "title": "B", "request": "Work", "plan": "Plan"},
            ],
            "links": [{"source": f"#{first.pk}", "target": f"#{second.pk}", "type": "blocks"}],
        }, run)
        self.assertTrue(TaskLink.objects.filter(source=first, target=second).exists())
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.stage, Task.Stage.IMPLEMENTATION)

    def test_epic_prerequisite_applies_to_its_children(self):
        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        prerequisite = Task.objects.create(title="Prerequisite", request="Work")
        child = Task.objects.create(title="Child", request="Work", parent=self.epic)
        blocks = LinkType.objects.get(is_dependency=True)
        TaskLink.objects.create(source=prerequisite, target=self.epic, link_type=blocks)
        self.assertIn(str(prerequisite.pk), execution_block_reason(child))
        with self.assertRaises(ValidationError):
            TaskLink.objects.create(source=child, target=self.epic, link_type=blocks)
        with self.assertRaises(ValidationError):
            TaskLink.objects.create(source=self.epic, target=child, link_type=blocks)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_breakdown_can_link_epic_to_external_prerequisite(self, wake):
        self.epic.stage = Task.Stage.BREAKDOWN
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        prerequisite = Task.objects.create(title="Other", request="Existing work")
        self.data["links"] = [{"source": f"#{prerequisite.pk}", "target": f"#{self.epic.pk}", "type": "blocks"}]
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        RunEvent.objects.create(run=run, kind="message", content=f"{START}\n{json.dumps(self.data)}\n{END}")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("approve_breakdown", args=[self.epic.pk]), {
                "version": self.epic.version, "stage_version": self.epic.stage_version,
                "run_id": run.pk, "breakdown": json.dumps(self.data),
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.epic.children.count(), 2)
        self.assertFalse(AgentRun.objects.filter(task__parent=self.epic).exists())
        self.assertIn(str(prerequisite.pk), execution_block_reason(self.epic.children.first()))

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_invalid_breakdown_is_atomic(self, wake):
        self.epic.stage = Task.Stage.BREAKDOWN
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        RunEvent.objects.create(run=run, kind="message", content=f"{START}\n{json.dumps(self.data)}\n{END}")
        self.data["links"].append({"source": "b", "target": "a", "type": "blocks"})
        response = self.client.post(reverse("approve_breakdown", args=[self.epic.pk]), {
            "version": self.epic.version, "stage_version": self.epic.stage_version,
            "run_id": run.pk, "breakdown": json.dumps(self.data),
        })
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.epic.children.exists())
        self.assertFalse(TaskLink.objects.exists())

    def test_missing_breakdown_link_type_is_reported(self):
        self.epic.stage = Task.Stage.BREAKDOWN
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        RunEvent.objects.create(run=run, kind="message", content=f"{START}\n{json.dumps(self.data)}\n{END}")
        LinkType.objects.filter(is_dependency=True).update(is_dependency=False)
        response = self.client.post(reverse("approve_breakdown", args=[self.epic.pk]), {
            "version": self.epic.version, "stage_version": self.epic.stage_version,
            "run_id": run.pk, "breakdown": json.dumps(self.data),
        })
        self.assertContains(response, "Configure the required link types", status_code=400)
        self.assertFalse(self.epic.children.exists())

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_dispatch_rechecks_dependencies(self, wake):
        first = Task.objects.create(title="First", request="First")
        second = Task.objects.create(
            title="Second", request="Second", plan="Plan",
            stage=Task.Stage.DEVELOPER, approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        continue_automatic_task(second.pk)
        pending = second.runs.get()
        self.assertEqual(pending.status, AgentRun.Status.PENDING)
        TaskLink.objects.create(source=first, target=second, link_type=LinkType.objects.get(is_dependency=True))
        self.assertIsNone(claim_next_run())
        first.status = Task.Status.ABANDONED
        first.save(update_fields=["status"])
        self.assertEqual(claim_next_run().pk, pending.pk)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_reconcile_requires_stopped_children(self, wake):
        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        child = Task.objects.create(title="Child", request="Work", parent=self.epic)
        AgentRun.objects.create(
            task=child, stage=Task.Stage.DEVELOPER, task_version=child.version,
            request_snapshot="Work", plan_snapshot="Plan", status=AgentRun.Status.RUNNING,
        )
        response = self.client.post(reverse("reconcile_breakdown", args=[self.epic.pk]), {
            "version": self.epic.version, "stage_version": self.epic.stage_version, "feedback": "Amend scope",
        })
        self.assertEqual(response.status_code, 409)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_dependency_release_launches_waiting_child(self, wake):
        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        first = Task.objects.create(
            title="First", request="Work", plan="Plan", parent=self.epic,
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.DEVELOPER,
        )
        second = Task.objects.create(
            title="Second", request="Work", plan="Plan", parent=self.epic,
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.DEVELOPER,
        )
        TaskLink.objects.create(source=first, target=second, link_type=LinkType.objects.get(is_dependency=True))
        continue_automatic_task(second.pk)
        self.assertFalse(second.runs.exists())
        first.status = Task.Status.DONE
        first.save(update_fields=["status"])
        wake_dependents(first.pk)
        self.assertEqual(second.runs.get().stage, Task.Stage.DEVELOPER)
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.stage, Task.Stage.IMPLEMENTATION)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_child_runs_follow_epic_brave_mode_changes(self, wake):
        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        epic_run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.IMPLEMENTATION, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.RUNNING,
        )
        toggle_url = reverse("set_task_brave_mode", args=[self.epic.pk])
        self.assertEqual(self.client.post(toggle_url, {
            "enabled": "true", "previous": "false", "confirmed": "true",
        }).status_code, 302)
        self.epic.refresh_from_db()
        self.assertTrue(self.epic.brave_mode)

        existing_child = Task.objects.create(
            title="Already running", request="Work", plan="Plan", parent=self.epic,
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.DEVELOPER,
        )
        existing_run = AgentRun.objects.create(
            task=existing_child, stage=Task.Stage.DEVELOPER, task_version=existing_child.version,
            request_snapshot="Work", plan_snapshot="Plan", status=AgentRun.Status.RUNNING, brave_mode=True,
        )
        enabled_child = Task.objects.create(
            title="Future enabled", request="Work", plan="Plan", parent=self.epic,
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.DEVELOPER,
        )
        continue_automatic_task(enabled_child.pk)
        enabled_child_run = enabled_child.runs.first()
        self.assertTrue(enabled_child_run.brave_mode)

        self.assertEqual(self.client.post(toggle_url, {
            "enabled": "false", "previous": "true",
        }).status_code, 302)
        self.epic.refresh_from_db()
        self.assertFalse(self.epic.brave_mode)
        existing_run.refresh_from_db()
        enabled_child_run.refresh_from_db()
        self.assertFalse(existing_run.brave_mode)
        self.assertFalse(enabled_child_run.brave_mode)

        disabled_child = Task.objects.create(
            title="Future disabled", request="Work", plan="Plan", parent=self.epic,
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.DEVELOPER,
        )
        continue_automatic_task(disabled_child.pk)
        self.assertFalse(disabled_child.runs.first().brave_mode)
        wake.assert_called()

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_child_testing_pass_finishes_and_wakes_epic_review(self, wake):
        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        child = Task.objects.create(
            title="Child", request="Work", plan="Plan", parent=self.epic,
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.TESTING,
            automatic_pause_reason="Assess testing",
        )
        page = self.client.get(reverse("task_detail", args=[child.pk]), {"next_action": "pass"})
        self.assertNotIn(Task.Stage.REVIEW, [step["key"] for step in page.context["workflow_steps"]])
        self.assertContains(page, "Saving finishes this task")
        response = self.client.post(reverse("record_gate", args=[child.pk]), {
            "version": child.version, "stage_version": child.stage_version,
            "result": "passed", "evidence": "Checks passed", "action": "advance",
        })
        self.assertEqual(response.status_code, 302)
        child.refresh_from_db()
        self.epic.refresh_from_db()
        self.assertEqual((child.stage, child.status, child.finished), (Task.Stage.FINISHED, Task.Status.DONE, True))
        self.assertFalse(child.runs.filter(stage=Task.Stage.REVIEW).exists())
        self.assertEqual(self.epic.stage, Task.Stage.REVIEW)
        self.assertEqual(self.epic.runs.get().stage, Task.Stage.REVIEW)
        self.assertFalse(self.epic.runs.filter(stage=Task.Stage.TESTING).exists())
        page = self.client.get(reverse("task_detail", args=[self.epic.pk]))
        self.assertNotIn(Task.Stage.TESTING, [step["key"] for step in page.context["workflow_steps"]])
        self.assertEqual(self.epic.status, Task.Status.READY)
        self.assertContains(self.client.get(reverse("task_detail", args=[child.pk])), "Reopen to Testing")
        review = self.epic.runs.get()
        self.assertNotIn("Checks passed", review.initial_prompt)
        self.assertIn("list_task_gate_decisions and get_gate_text", review.initial_prompt)
        review.status = AgentRun.Status.COMPLETED
        review.save(update_fields=["status"])
        recommendation = {
            "result": "passed", "recommendation": "advance", "summary": "Reviewed",
            "evidence": "Combined implementation meets the Epic plan", "untested": "None", "reason": "Ready",
        }
        RunEvent.objects.create(run=review, kind="message", content=(
                "FLAMETHROWER_GATE_RECOMMENDATION\n" + json.dumps(recommendation) + "\nEND_FLAMETHROWER_GATE_RECOMMENDATION"
        ))
        from ..automation import continue_automatic_run

        continue_automatic_run(review.pk)
        self.epic.refresh_from_db()
        self.assertEqual((self.epic.stage, self.epic.status), (Task.Stage.FINISHED, Task.Status.DONE))
        self.assertEqual(list(self.epic.gate_decisions.values_list("stage", flat=True)), [Task.Stage.REVIEW])

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_legacy_epic_testing_pass_still_starts_epic_review(self, wake):
        self.epic.stage = Task.Stage.TESTING
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.automatic_pause_reason = "Assess testing"
        self.epic.save()
        Task.objects.create(title="Child", request="Work", parent=self.epic, status=Task.Status.DONE)
        response = self.client.post(reverse("record_gate", args=[self.epic.pk]), {
            "version": self.epic.version, "stage_version": self.epic.stage_version,
            "result": "passed", "evidence": "Checks passed", "action": "advance",
        })
        self.assertEqual(response.status_code, 302)
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.stage, Task.Stage.REVIEW)
        self.assertEqual(self.epic.runs.get().stage, Task.Stage.REVIEW)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_completed_legacy_epic_testing_continues_to_review_without_a_testing_gate(self, wake):
        from ..automation import continue_automatic_run

        self.epic.stage = Task.Stage.TESTING
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        Task.objects.create(title="Child", request="Work", parent=self.epic, status=Task.Status.DONE)
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.TESTING, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        recommendation = {
            "result": "failed", "recommendation": "hold", "summary": "Needs review",
            "evidence": "Historical testing findings", "untested": "None", "reason": "Review findings",
        }
        RunEvent.objects.create(run=run, kind="message", content=(
                "FLAMETHROWER_GATE_RECOMMENDATION\n" + json.dumps(recommendation) + "\nEND_FLAMETHROWER_GATE_RECOMMENDATION"
        ))
        continue_automatic_run(run.pk)
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.stage, Task.Stage.REVIEW)
        self.assertEqual(self.epic.runs.first().stage, Task.Stage.REVIEW)
        self.assertEqual(self.epic.runs.first().context_snapshot, "")
        self.assertFalse(self.epic.gate_decisions.filter(stage=Task.Stage.TESTING).exists())

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_paused_legacy_epic_can_continue_to_review_without_resolving_old_testing_gate(self, wake):
        self.epic.stage = Task.Stage.TESTING
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.automatic_pause_reason = "Inspect old testing"
        self.epic.save()
        Task.objects.create(title="Child", request="r", parent=self.epic, status=Task.Status.DONE)
        old_gate = GateDecision.objects.create(
            task=self.epic, stage=Task.Stage.TESTING, task_version=self.epic.version,
            work_cycle=self.epic.work_cycle, result=GateDecision.Result.FAILED, evidence="Old finding",
        )
        self.assertContains(self.client.get(reverse("task_detail", args=[self.epic.pk])), "Continue to Review")
        response = self.client.post(reverse("continue_task", args=[self.epic.pk]), {
            "version": self.epic.version, "stage_version": self.epic.stage_version,
        })
        self.assertEqual(response.status_code, 302)
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.stage, Task.Stage.REVIEW)
        self.assertEqual(self.epic.automatic_pause_reason, "")
        self.assertEqual(self.epic.runs.get().stage, Task.Stage.REVIEW)
        old_gate.refresh_from_db()
        self.assertFalse(old_gate.advanced)
        self.assertEqual(old_gate.evidence, "Old finding")

    def test_testing_prompt_requires_all_reporting_in_gate_json(self):
        from ..agent_prompts import build_initial_prompt

        child = Task.objects.create(title="Child", request="Work", parent=self.epic)
        run = AgentRun.objects.create(
            task=child, stage=Task.Stage.TESTING, task_version=child.version,
            request_snapshot="Change", plan_snapshot="Design",
        )
        prompt = build_initial_prompt(run)
        self.assertIn("put all reporting only in the gate recommendation JSON", prompt)
        self.assertIn("each check, its actual result and any failures in evidence", prompt)
        self.assertIn("Markdown bullet lists", prompt)
        self.assertIn("Omit setup mistakes", prompt)
        self.assertIn("task-caused failures from pre-existing or unrelated ones", prompt)
        self.assertIn("all unverified areas in untested", prompt)
        self.assertIn("question and deferred-task turns remain separate", prompt)
        example = prompt.split("\nFLAMETHROWER_GATE_RECOMMENDATION\n", 1)[1].split(
            "\nEND_FLAMETHROWER_GATE_RECOMMENDATION\n", 1,
        )[0]
        self.assertEqual(set(json.loads(example)), {"result", "recommendation", "summary", "evidence", "untested", "reason"})
        self.assertIn("Keep markers on their own lines", prompt)

    def test_testing_prompt_scopes_checks_and_directs_current_developer_history_lookup(self):
        from ..agent_prompts import build_initial_prompt

        child = Task.objects.create(title="Child", request="Work", parent=self.epic, version=3, work_cycle=2)
        run = AgentRun.objects.create(
            task=child, stage=Task.Stage.TESTING, task_version=3, work_cycle=2,
            request_snapshot="Change", plan_snapshot="Design",
        )
        prompt = build_initial_prompt(run)
        self.assertIn(f"TESTING HISTORY: Task #{child.pk}, task version 3, work cycle 2.", prompt)
        self.assertIn("Use list_task_runs", prompt)
        self.assertIn("most recent preceding Developer run", prompt)
        self.assertIn("get_run/get_run_event", prompt)
        self.assertIn("stale-version/cycle runs are not current proof", prompt)
        self.assertIn("Keep explicit acceptance requirements mandatory", prompt)
        self.assertIn("Run each selected check once", prompt)
        self.assertIn("not for confidence alone", prompt)
        self.assertIn("never present it as your execution", prompt)
        self.assertIn("If history is unavailable", prompt)

    def test_legacy_epic_testing_prompt_focuses_on_integration_gaps(self):
        from ..agent_prompts import build_initial_prompt

        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.TESTING, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design",
        )
        prompt = build_initial_prompt(run)
        self.assertIn("applies to the child's current version and work cycle", prompt)
        self.assertIn("cross-child integration and uncovered Epic acceptance requirements", prompt)
        self.assertIn("do not repeat each child's test suite", prompt)

    def test_child_prompt_includes_current_epic_plan_once_and_preserves_run_snapshot(self):
        from ..agent_prompts import build_initial_prompt

        child = Task.objects.create(title="Child", request="Work", parent=self.epic, plan="Live guidance")
        run = AgentRun.objects.create(
            task=child, stage=Task.Stage.DEVELOPER, task_version=child.version,
            request_snapshot="Change",
            plan_snapshot="Snapshot guidance\n\nEpic approved plan:\nObsolete Epic design",
        )
        prompt = build_initial_prompt(run)
        self.assertIn("APPROVED PLAN:\nSnapshot guidance", prompt)
        self.assertNotIn("Live guidance", prompt)
        self.assertNotIn("Obsolete Epic design", prompt)
        self.assertEqual(prompt.count("Design"), 1)
        run.refresh_from_db()
        self.assertIn("Obsolete Epic design", run.plan_snapshot)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_legacy_epic_testing_preserves_active_and_interrupted_runs(self, wake):
        from ..acp import AcpUnavailable, create_run

        for status in (AgentRun.Status.RUNNING, AgentRun.Status.INTERRUPTED):
            with self.subTest(status=status):
                epic = Task.objects.create(
                    title="Legacy Epic", request="r", kind=Task.Kind.EPIC,
                    stage=Task.Stage.TESTING, approval_state=Task.ApprovalState.PLAN_APPROVED,
                )
                Task.objects.create(title="Child", request="r", parent=epic, status=Task.Status.DONE)
                run = AgentRun.objects.create(task=epic, stage=Task.Stage.TESTING, task_version=0, status=status)
                continue_automatic_task(epic.pk)
                epic.refresh_from_db()
                run.refresh_from_db()
                self.assertEqual((epic.stage, run.status), (Task.Stage.TESTING, status))
                self.assertEqual(epic.runs.count(), 1)
                with self.assertRaisesMessage(AcpUnavailable, "Epic Testing was removed"):
                    create_run(epic, stage=Task.Stage.TESTING, task_version=0)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_queued_legacy_epic_testing_is_cancelled_and_review_is_scheduled(self, wake):
        from ..agent_scheduler import claim_next_run

        self.epic.stage = Task.Stage.TESTING
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        Task.objects.create(title="Child", request="r", parent=self.epic, status=Task.Status.DONE)
        queued = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.TESTING, task_version=self.epic.version,
            status=AgentRun.Status.PENDING, initial_prompt="Legacy test",
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.assertIsNone(claim_next_run())
        queued.refresh_from_db()
        self.epic.refresh_from_db()
        self.assertEqual(queued.status, AgentRun.Status.CANCELLED)
        self.assertIsNotNone(queued.finished_at)
        self.assertEqual(self.epic.stage, Task.Stage.REVIEW)
        self.assertEqual(self.epic.runs.first().stage, Task.Stage.REVIEW)
        self.assertTrue(queued.events.filter(kind="status", content__contains="Epic Testing was removed").exists())

    def test_review_summary_is_visual_escaped_and_survives_automatic_completion(self):
        from ..agent_prompts import build_initial_prompt
        from ..automation import continue_automatic_run

        self.epic.stage = Task.Stage.REVIEW
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        Task.objects.create(title="Child", request="Work", parent=self.epic, status=Task.Status.DONE)
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.REVIEW, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        prompt = build_initial_prompt(run)
        self.assertIn('"work_summary"', prompt)
        self.assertIn("Do not treat abandoned tasks as completed", prompt)
        self.assertIn("Put all review findings in the gate recommendation JSON", prompt)
        self.assertIn("specific location when known", prompt)
        example = prompt.split("\nFLAMETHROWER_GATE_RECOMMENDATION\n", 1)[1].split("\nEND_FLAMETHROWER_GATE_RECOMMENDATION", 1)[0]
        self.assertIn("work_summary", json.loads(example))
        recommendation = {
            "result": "passed", "recommendation": "advance", "summary": "Reviewed",
            "evidence": "Integration checked", "untested": "Browser", "reason": "Passed",
            "work_summary": {
                "overview": "People can see progress.",
                "highlights": [{
                    "title": "Progress view", "detail": "<script>unsafe</script>",
                    "evidence": "Inspected task list", "how_to_see": "Open the index",
                }],
                "limitations": "Browser not checked",
            },
        }
        RunEvent.objects.create(run=run, kind="message", content=(
                "FLAMETHROWER_GATE_RECOMMENDATION\n" + json.dumps(recommendation) + "\nEND_FLAMETHROWER_GATE_RECOMMENDATION"
        ))
        url = reverse("task_detail", args=[self.epic.pk])
        page = self.client.get(url)
        self.assertContains(page, "People can see progress.")
        self.assertContains(page, "Progress view")
        self.assertContains(page, "&lt;script&gt;unsafe&lt;/script&gt;")
        self.assertNotContains(page, "<script>unsafe</script>")
        self.assertContains(page, "Browser not checked")
        self.assertContains(page, "Agent recommends advance")
        continue_automatic_run(run.pk)
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.stage, Task.Stage.FINISHED)
        self.assertContains(self.client.get(url), "People can see progress.")
        Task.objects.filter(pk=self.epic.pk).update(work_cycle=self.epic.work_cycle + 1)
        self.assertNotContains(self.client.get(url), "People can see progress.")

    def test_missing_or_malformed_review_summary_does_not_change_gate_recommendation(self):
        from ..recommendations import final_agent_report

        self.epic.stage = Task.Stage.REVIEW
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.REVIEW, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        gate = {
            "result": "passed", "recommendation": "advance", "summary": "Reviewed",
            "evidence": "Checked", "untested": "None", "reason": "Passed",
        }
        event = RunEvent.objects.create(run=run, kind="message", content=(
                "FLAMETHROWER_GATE_RECOMMENDATION\n" + json.dumps(gate) + "\nEND_FLAMETHROWER_GATE_RECOMMENDATION"
        ))
        url = reverse("task_detail", args=[self.epic.pk])
        self.assertContains(self.client.get(url), "No valid visual summary was provided")
        gate["work_summary"] = {"overview": "Incomplete", "highlights": [{"title": "Missing details"}], "limitations": "Unknown"}
        event.content = "FLAMETHROWER_GATE_RECOMMENDATION\n" + json.dumps(gate) + "\nEND_FLAMETHROWER_GATE_RECOMMENDATION"
        event.save(update_fields=["content"])
        report = final_agent_report([event])
        self.assertIsNone(report["work_summary"])
        self.assertEqual(report["recommendation"]["recommendation"], "advance")
        self.assertContains(self.client.get(url), "No valid visual summary was provided")

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_automatic_child_testing_pass_releases_next_child(self, wake):
        from ..automation import continue_automatic_run

        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        first = Task.objects.create(
            title="First", request="Work", plan="Plan", parent=self.epic,
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.TESTING,
        )
        second = Task.objects.create(
            title="Second", request="Work", plan="Plan", parent=self.epic,
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.DEVELOPER,
        )
        TaskLink.objects.create(source=first, target=second, link_type=LinkType.objects.get(is_dependency=True))
        run = AgentRun.objects.create(
            task=first, stage=Task.Stage.TESTING, task_version=first.version,
            request_snapshot="Work", plan_snapshot="Plan", status=AgentRun.Status.COMPLETED,
        )
        recommendation = {
            "result": "passed", "recommendation": "advance", "summary": "Passed",
            "evidence": "Checks passed", "untested": "None", "reason": "Passed",
        }
        RunEvent.objects.create(run=run, kind="message", content=(
                "FLAMETHROWER_GATE_RECOMMENDATION\n" + json.dumps(recommendation) + "\nEND_FLAMETHROWER_GATE_RECOMMENDATION"
        ))
        with self.captureOnCommitCallbacks(execute=True):
            continue_automatic_run(run.pk)
        first.refresh_from_db()
        self.assertEqual((first.stage, first.status), (Task.Stage.FINISHED, Task.Status.DONE))
        self.assertEqual(second.runs.get().stage, Task.Stage.DEVELOPER)
        self.assertFalse(first.runs.filter(stage=Task.Stage.REVIEW).exists())

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_removing_epic_prerequisite_wakes_its_children(self, wake):
        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        prerequisite = Task.objects.create(title="Prerequisite", request="Work")
        child = Task.objects.create(
            title="Child", request="Work", plan="Plan", parent=self.epic,
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.DEVELOPER,
        )
        link = TaskLink.objects.create(
            source=prerequisite, target=self.epic, link_type=LinkType.objects.get(is_dependency=True),
        )
        continue_automatic_task(child.pk)
        self.assertFalse(child.runs.exists())
        with self.captureOnCommitCallbacks(execute=True):
            link.delete()
        self.assertEqual(child.runs.get().stage, Task.Stage.DEVELOPER)

    def test_cannot_reopen_prerequisite_while_dependent_epic_child_runs(self):
        prerequisite = Task.objects.create(
            title="Prerequisite", request="Work", plan="Plan", status=Task.Status.DONE,
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.FINISHED,
        )
        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        child = Task.objects.create(title="Child", request="Work", parent=self.epic)
        TaskLink.objects.create(
            source=prerequisite, target=self.epic, link_type=LinkType.objects.get(is_dependency=True),
        )
        AgentRun.objects.create(
            task=child, stage=Task.Stage.DEVELOPER, task_version=child.version,
            request_snapshot="Work", plan_snapshot="Plan", status=AgentRun.Status.RUNNING,
        )
        response = self.client.post(reverse("reopen_task", args=[prerequisite.pk]), {
            "version": prerequisite.version, "stage_version": prerequisite.stage_version,
        })
        self.assertEqual(response.status_code, 409)
        prerequisite.refresh_from_db()
        self.assertEqual(prerequisite.status, Task.Status.DONE)

    def test_epic_gate_cannot_be_waived_without_a_recorded_failure(self):
        self.epic.stage = Task.Stage.REVIEW
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.automatic_pause_reason = "Review gate"
        self.epic.save()
        Task.objects.create(title="Child", request="Work", parent=self.epic, status=Task.Status.ABANDONED)
        response = self.client.post(reverse("record_gate", args=[self.epic.pk]), {
            "version": self.epic.version, "stage_version": self.epic.stage_version,
            "result": "failed", "evidence": "failure", "waiver": "skip", "action": "advance",
        })
        self.assertEqual(response.status_code, 409)
        self.assertFalse(GateDecision.objects.filter(task=self.epic).exists())

    def test_epic_failure_requires_reconciliation_before_passing(self):
        self.epic.stage = Task.Stage.REVIEW
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.automatic_pause_reason = "Review gate"
        self.epic.save()
        Task.objects.create(title="Child", request="Work", parent=self.epic, status=Task.Status.ABANDONED)
        GateDecision.objects.create(
            task=self.epic, stage=Task.Stage.REVIEW, task_version=self.epic.version,
            work_cycle=self.epic.work_cycle, result=GateDecision.Result.FAILED, evidence="Failure", advanced=False,
        )
        response = self.client.post(reverse("record_gate", args=[self.epic.pk]), {
            "version": self.epic.version, "stage_version": self.epic.stage_version,
            "result": "passed", "evidence": "Pass", "action": "advance",
        })
        self.assertContains(response, "Reconcile the breakdown or record a human waiver.", status_code=409)

    @patch("tasks.dependencies.wake_dependents")
    def test_human_can_waive_failed_epic_review_with_reason(self, wake):
        self.epic.stage = Task.Stage.REVIEW
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.automatic_pause_reason = "Review gate"
        self.epic.save()
        Task.objects.create(title="Child", request="Work", parent=self.epic, status=Task.Status.DONE, stage=Task.Stage.FINISHED)
        original = GateDecision.objects.create(
            task=self.epic, stage=Task.Stage.REVIEW, task_version=self.epic.version,
            work_cycle=self.epic.work_cycle, result=GateDecision.Result.FAILED, evidence="Review findings",
            advanced=False, automatic=True,
        )
        url = reverse("record_gate", args=[self.epic.pk])
        values = {
            "version": self.epic.version, "stage_version": self.epic.stage_version,
            "gate_action": "waiver", "result": "failed", "evidence": "Review findings",
            "waiver": "Accepted the identified risks", "action": "advance",
        }
        missing_reason = self.client.post(url, {**values, "waiver": ""})
        self.assertEqual(missing_reason.status_code, 400)
        self.assertEqual(self.epic.gate_decisions.count(), 1)
        response = self.client.post(url, values)
        self.assertRedirects(response, reverse("task_detail", args=[self.epic.pk]), fetch_redirect_response=False)
        self.epic.refresh_from_db()
        self.assertEqual((self.epic.status, self.epic.stage), (Task.Status.DONE, Task.Stage.FINISHED))
        decision = self.epic.gate_decisions.first()
        self.assertEqual((decision.result, decision.waiver, decision.recorded_by, decision.advanced),
                         ("failed", "Accepted the identified risks", "human", True))
        self.assertTrue(self.epic.gate_decisions.filter(pk=original.pk, result="failed").exists())
        wake.assert_called_once_with(self.epic.pk)

    def test_failed_epic_waiver_cannot_be_recorded_by_mcp_or_as_unverified(self):
        from ..forms import GateDecisionForm
        from ..views.workflow import save_gate_decision

        self.epic.stage = Task.Stage.REVIEW
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        Task.objects.create(title="Child", request="Work", parent=self.epic, status=Task.Status.DONE, stage=Task.Stage.FINISHED)
        GateDecision.objects.create(
            task=self.epic, stage=Task.Stage.REVIEW, task_version=self.epic.version,
            work_cycle=self.epic.work_cycle, result="failed", evidence="Review findings", advanced=False,
        )
        values = {
            "version": self.epic.version, "stage_version": self.epic.stage_version,
            "gate_action": "waiver", "result": "failed", "evidence": "Review findings",
            "waiver": "Accept risk", "action": "advance",
        }
        form = GateDecisionForm(values)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIn("Only a human", save_gate_decision(self.epic, form, actor="mcp"))
        form = GateDecisionForm({**values, "result": "unverified"})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIn("preserve the failed result", save_gate_decision(self.epic, form))
        form = GateDecisionForm({**values, "gate_action": ""})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIn("Select Waiver / Force", save_gate_decision(self.epic, form))
        self.assertEqual(self.epic.gate_decisions.count(), 1)

    def test_failed_epic_gate_shows_waiver_instead_of_pass_or_rerun(self):
        self.epic.stage = Task.Stage.REVIEW
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.automatic_pause_reason = "Review gate"
        self.epic.save()
        Task.objects.create(title="Child", request="Work", parent=self.epic, status=Task.Status.DONE, stage=Task.Stage.FINISHED)
        GateDecision.objects.create(
            task=self.epic, stage=Task.Stage.REVIEW, task_version=self.epic.version,
            work_cycle=self.epic.work_cycle, result="failed", evidence="Review findings", advanced=False,
        )
        url = reverse("task_detail", args=[self.epic.pk])
        page = self.client.get(url)
        self.assertContains(page, "?next_action=waiver#next-action")
        self.assertNotContains(page, "?next_action=pass#next-action")
        self.assertNotContains(page, "?next_action=run#next-action")
        waiver = self.client.get(url, {"next_action": "waiver"})
        self.assertContains(waiver, 'name="result" value="failed"')
        self.assertContains(waiver, "Waiver reason (required)")
        stale = self.client.get(url, {"next_action": "pass"})
        self.assertNotContains(stale, f'action="{reverse("record_gate", args=[self.epic.pk])}"')
        stale = self.client.get(url, {"next_action": "run"})
        self.assertNotContains(stale, f'action="{reverse("start_run", args=[self.epic.pk])}"')

    def test_epic_gate_does_not_offer_actions_when_child_is_unfinished(self):
        self.epic.stage = Task.Stage.REVIEW
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.automatic_pause_reason = "Review gate"
        self.epic.save()
        Task.objects.create(title="Unfinished", request="Work", parent=self.epic)
        page = self.client.get(reverse("task_detail", args=[self.epic.pk]))
        self.assertContains(page, "Finish or abandon all child tasks and resolve prerequisites")
        self.assertNotContains(page, "?next_action=pass#next-action")

    @patch("tasks.dependencies.wake_dependents")
    @patch("tasks.automation.continue_automatic_task")
    def test_human_can_pass_epic_after_unverified_agent_hold(self, continue_task, wake):
        self.epic.stage = Task.Stage.REVIEW
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.automatic_pause_reason = "Review the gate recommendation and record a manual decision before continuing."
        self.epic.save()
        Task.objects.create(title="Child", request="Work", parent=self.epic, status=Task.Status.DONE, stage=Task.Stage.FINISHED)
        GateDecision.objects.create(
            task=self.epic, stage=Task.Stage.REVIEW, task_version=self.epic.version, work_cycle=self.epic.work_cycle,
            result=GateDecision.Result.UNVERIFIED, evidence="Broker untested", advanced=False, automatic=True,
        )
        response = self.client.post(reverse("record_gate", args=[self.epic.pk]), {
            "version": self.epic.version, "stage_version": self.epic.stage_version,
            "result": "passed", "evidence": "Verified against the live broker", "action": "advance",
        })
        self.assertRedirects(response, reverse("task_detail", args=[self.epic.pk]), fetch_redirect_response=False)
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.stage, Task.Stage.FINISHED)

    def test_edited_epic_waits_for_child_runs(self):
        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        child = Task.objects.create(title="Child", request="Work", parent=self.epic)
        AgentRun.objects.create(
            task=child, stage=Task.Stage.DEVELOPER, task_version=child.version,
            request_snapshot="Work", plan_snapshot="Plan", status=AgentRun.Status.RUNNING,
        )
        response = self.client.post(reverse("update_task_request", args=[self.epic.pk]), {
            "version": self.epic.version, "stage_version": self.epic.stage_version, "request": "New request",
        })
        self.assertEqual(response.status_code, 409)
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.request, "Change")

    def test_editing_approved_epic_pauses_unfinished_children(self):
        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        child = Task.objects.create(title="Child", request="Work", parent=self.epic)
        response = self.client.post(reverse("update_task_request", args=[self.epic.pk]), {
            "version": self.epic.version, "stage_version": self.epic.stage_version, "request": "New request",
        })
        self.assertEqual(response.status_code, 200)
        self.epic.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual(self.epic.approval_state, Task.ApprovalState.DRAFT)
        self.assertIn("Epic plan changed", child.automatic_pause_reason)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_reconciliation_preserves_completed_child_and_creates_followup(self, wake):
        self.epic.stage = Task.Stage.BREAKDOWN
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        child = Task.objects.create(
            title="Old", request="Old scope", plan="Old plan\n\nEpic approved plan:\nDesign",
            parent=self.epic, approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.FINISHED,
            status=Task.Status.DONE,
        )
        data = {"tasks": [{"key": "a", "existing_id": child.pk, "title": "New",
                           "request": "New scope", "plan": "New plan"}], "links": []}
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        RunEvent.objects.create(run=run, kind="message", content=f"{START}\n{json.dumps(data)}\n{END}")
        page = self.client.get(reverse("task_detail", args=[self.epic.pk]))
        self.assertContains(page, "the completed task will be kept and a follow-up created")
        self.assertContains(page, "Old scope")
        response = self.client.post(reverse("approve_breakdown", args=[self.epic.pk]), {
            "version": self.epic.version, "stage_version": self.epic.stage_version,
            "run_id": run.pk, "breakdown": json.dumps(data),
        })
        self.assertEqual(response.status_code, 302)
        child.refresh_from_db()
        self.assertEqual((child.status, child.stage, child.request, child.version),
                         (Task.Status.DONE, Task.Stage.FINISHED, "Old scope", 0))
        followup = self.epic.children.exclude(pk=child.pk).get()
        self.assertEqual((followup.status, followup.stage, followup.request),
                         (Task.Status.READY, Task.Stage.DEVELOPER, "New scope"))
        self.assertIn(f"Follow-up to completed task #{child.pk}", followup.plan)
        self.assertIn(f"Follow-up to completed task #{child.pk}", followup.approvals.get().content)

    def test_reconciliation_preserves_unchanged_child_evidence_and_updates_title(self):
        from ..breakdown import accept_breakdown

        self.epic.stage = Task.Stage.BREAKDOWN
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.plan = "Revised Epic plan"
        self.epic.save()
        child = Task.objects.create(
            title="Old title", request="Scope", plan="Work\n\nEpic approved plan:\nOld Epic plan",
            parent=self.epic, approval_state=Task.ApprovalState.PLAN_APPROVED,
            stage=Task.Stage.TESTING, version=3, work_cycle=2,
        )
        old_run = AgentRun.objects.create(
            task=child, stage=Task.Stage.TESTING, task_version=3, work_cycle=2,
            request_snapshot="Scope", plan_snapshot=child.plan, status=AgentRun.Status.COMPLETED,
        )
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot=self.epic.plan, status=AgentRun.Status.COMPLETED,
        )
        accept_breakdown(self.epic, {"tasks": [{
            "key": "a", "existing_id": child.pk, "title": "New title", "request": "Scope", "plan": "Work",
        }], "links": []}, run)
        child.refresh_from_db()
        self.assertEqual((child.title, child.stage, child.version, child.work_cycle),
                         ("New title", Task.Stage.TESTING, 3, 2))
        self.assertEqual(child.plan, old_run.plan_snapshot)
        self.assertEqual(child.runs.get().pk, old_run.pk)

    def test_breakdown_prompt_uses_task_guidance_without_copying_epic_plan(self):
        from ..agent_prompts import _breakdown_instructions, build_initial_prompt

        child = Task.objects.create(
            title="Child", request="Scope", plan="Work\n\nEpic approved plan:\nOld design",
            parent=self.epic, stage=Task.Stage.TESTING,
        )
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=0,
            request_snapshot="Change", plan_snapshot="Design",
        )
        prompt = _breakdown_instructions(run)
        self.assertIn('"plan": "Work"', prompt)
        self.assertNotIn("Old design", prompt)
        self.assertIn("Preserve its title, request and task-specific plan exactly", prompt)
        child_run = AgentRun.objects.create(
            task=child, stage=Task.Stage.TESTING, task_version=0,
            request_snapshot="Scope", plan_snapshot=child.plan,
        )
        self.assertIn("Current approved Epic plan:\nDesign", build_initial_prompt(child_run))

    def test_reconciliation_maps_completed_child_id_links_to_followup(self):
        from ..breakdown import accept_breakdown

        self.epic.stage = Task.Stage.BREAKDOWN
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        old = Task.objects.create(
            title="Done", request="Old", plan="Old", parent=self.epic,
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.FINISHED, status=Task.Status.DONE,
        )
        remaining = Task.objects.create(
            title="Remaining", request="Scope", plan="Work", parent=self.epic,
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.TESTING,
        )
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        proposal = {"tasks": [
            {"key": "followup", "existing_id": old.pk, "title": "Extra", "request": "Extra", "plan": "Plan"},
            {"key": "remaining", "existing_id": remaining.pk, "title": "Remaining", "request": "Scope", "plan": "Work"},
        ], "links": [{"source": f"#{old.pk}", "target": "remaining", "type": "blocks"}]}
        RunEvent.objects.create(run=run, kind="message", content=f"{START}\n{json.dumps(proposal)}\n{END}")
        page = self.client.get(reverse("task_detail", args=[self.epic.pk]))
        self.assertContains(page, f"Follow-up to #{old.pk}: Extra")
        accept_breakdown(self.epic, proposal, run)
        followup = self.epic.children.exclude(pk__in=[old.pk, remaining.pk]).get()
        self.assertTrue(TaskLink.objects.filter(source=followup, target=remaining, link_type__is_dependency=True).exists())
        self.assertFalse(TaskLink.objects.filter(source=old, target=remaining, link_type__is_dependency=True).exists())
        remaining.refresh_from_db()
        self.assertEqual((remaining.stage, remaining.version), (Task.Stage.TESTING, 0))

    def test_reconciliation_restarts_changed_unfinished_child(self):
        from ..breakdown import accept_breakdown

        self.epic.stage = Task.Stage.BREAKDOWN
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        child = Task.objects.create(
            title="Child", request="Old", plan="Plan", parent=self.epic,
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.TESTING,
        )
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        accept_breakdown(self.epic, {"tasks": [{
            "key": "a", "existing_id": child.pk, "title": "Child", "request": "New", "plan": "Plan",
        }], "links": []}, run)
        child.refresh_from_db()
        self.assertEqual((child.stage, child.version, child.work_cycle, child.request),
                         (Task.Stage.DEVELOPER, 1, 1, "New"))

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_reconciliation_of_terminal_children_starts_epic_review(self, wake):
        self.epic.stage = Task.Stage.BREAKDOWN
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        child = Task.objects.create(
            title="Child", request="Scope", plan="Work\n\nEpic approved plan:\nDesign",
            parent=self.epic, approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.FINISHED,
            status=Task.Status.DONE,
        )
        data = {"tasks": [{"key": "a", "existing_id": child.pk, "title": "Child",
                           "request": "Scope", "plan": "Work"}], "links": []}
        run = AgentRun.objects.create(
            task=self.epic, stage=Task.Stage.BREAKDOWN, task_version=self.epic.version,
            request_snapshot="Change", plan_snapshot="Design", status=AgentRun.Status.COMPLETED,
        )
        RunEvent.objects.create(run=run, kind="message", content=f"{START}\n{json.dumps(data)}\n{END}")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("approve_breakdown", args=[self.epic.pk]), {
                "version": self.epic.version, "stage_version": self.epic.stage_version,
                "run_id": run.pk, "breakdown": json.dumps(data),
            })
        self.assertEqual(response.status_code, 302)
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.stage, Task.Stage.REVIEW)
        self.assertEqual(self.epic.runs.first().stage, Task.Stage.REVIEW)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_epic_gates_wait_for_all_terminal_children(self, wake):
        self.epic.stage = Task.Stage.IMPLEMENTATION
        self.epic.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.epic.save()
        child = Task.objects.create(title="Child", request="Work", parent=self.epic)
        continue_automatic_task(self.epic.pk)
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.stage, Task.Stage.IMPLEMENTATION)
        child.status = Task.Status.ABANDONED
        child.save(update_fields=["status"])
        continue_automatic_task(self.epic.pk)
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.stage, Task.Stage.REVIEW)
        self.assertEqual(self.epic.runs.first().stage, Task.Stage.REVIEW)
        self.assertIn("Abandoned children are not", self.epic.runs.first().initial_prompt)
