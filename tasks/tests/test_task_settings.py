from django.test import Client, TestCase
from django.urls import reverse
from unittest.mock import patch

from ..breakdown import EPIC_CHILD_REVISION_PAUSE
from ..models import AcpEndpoint, AgentRun, Approval, Task


class TaskSettingsTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(
            title="Work", request="Original request", plan="Original plan",
            stage=Task.Stage.REVIEW, approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        self.endpoint = AcpEndpoint.objects.create(name="Worker", worker_id="settings-worker")

    def test_task_heading_shows_id_stage_and_status_badges(self):
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))

        self.assertContains(
            page,
            f'<span class="badge">#{self.task.pk}</span>'
            f'<span class="badge">{self.task.get_stage_display()}</span>'
            f'<span class="badge">{self.task.get_status_display()}</span>',
            html=True,
        )

    def metadata(self, **changes):
        self.task.refresh_from_db()
        data = {
            "version": self.task.version, "stage_version": self.task.stage_version,
            "status": self.task.status,
            "severity": self.task.severity, "blocked_reason": self.task.blocked_reason, "return_to": "settings",
        }
        return self.client.post(reverse("set_task_metadata", args=[self.task.pk]), {**data, **changes})

    def test_settings_sections_and_plan_edit_actions_are_in_the_right_tabs(self):
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        html = page.content.decode()
        settings = html.split('<div id="settings" data-task-tab-panel>', 1)[1]
        for heading in ("Brave Mode", "Block task", "Abandon task", "Severity", "ACP selection and endpoint"):
            self.assertIn(f"<h2>{heading}</h2>", settings)
        plan = html.split('<div id="plan" data-task-tab-panel>', 1)[1].split('<div id="history"', 1)[0]
        self.assertLess(plan.index("Original plan"), plan.index('id="edit-request-plan"'))
        self.assertNotIn("work-type-suggestion", plan)
        self.assertNotIn("Work type", html)
        self.assertIn(reverse("edit_task_request", args=[self.task.pk]), plan)
        self.assertIn(reverse("edit_task_plan", args=[self.task.pk]), plan)

    def test_classification_preserves_state_and_content_while_running(self):
        AgentRun.objects.create(task=self.task, task_version=0, status=AgentRun.Status.RUNNING)
        self.assertRedirects(self.metadata(severity=Task.Severity.CRITICAL),
                             reverse("task_detail", args=[self.task.pk]) + "#settings")
        self.task.refresh_from_db()
        self.assertEqual((self.task.approval_state, self.task.stage, self.task.status, self.task.version),
                         (Task.ApprovalState.PLAN_APPROVED, Task.Stage.REVIEW, Task.Status.READY, 0))
        self.assertEqual((self.task.request, self.task.plan), ("Original request", "Original plan"))
        self.assertEqual(self.task.severity, Task.Severity.CRITICAL)

    def test_block_requires_reason_then_can_unblock_without_resetting_workflow(self):
        response = self.metadata(status=Task.Status.BLOCKED, blocked_reason="")
        self.assertEqual(response.status_code, 400)
        self.assertTemplateUsed(response, "tasks/detail.html")
        self.assertContains(response, "Explain the constraint", status_code=400)
        self.assertEqual(self.metadata(status=Task.Status.BLOCKED, blocked_reason="Waiting for access").status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual((self.task.status, self.task.blocked_reason), (Task.Status.BLOCKED, "Waiting for access"))
        self.assertEqual(self.metadata(status=Task.Status.READY).status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual((self.task.stage, self.task.approval_state), (Task.Stage.REVIEW, Task.ApprovalState.PLAN_APPROVED))
        self.assertTrue(self.task.automatic_pause_reason)

    def test_abandon_and_restore_keep_approvals_and_stage(self):
        self.assertEqual(self.metadata(status=Task.Status.ABANDONED).status_code, 302)
        self.assertEqual(self.metadata(status=Task.Status.READY).status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual((self.task.stage, self.task.approval_state), (Task.Stage.REVIEW, Task.ApprovalState.PLAN_APPROVED))

    def test_acp_selection_changes_independently_and_rejects_stale_or_running_updates(self):
        url = reverse("set_task_acp", args=[self.task.pk])
        values = {
            "version": 0, "stage_version": 0, "acp_selection": Task.AcpSelection.EXPLICIT,
            "selected_acp_endpoint": self.endpoint.pk,
        }
        self.assertEqual(Client(enforce_csrf_checks=True).post(url, values).status_code, 403)
        self.assertEqual(self.client.post(url, values).status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual(self.task.selected_acp_endpoint_id, self.endpoint.pk)
        self.assertEqual((self.task.stage, self.task.approval_state, self.task.version),
                         (Task.Stage.REVIEW, Task.ApprovalState.PLAN_APPROVED, 0))
        self.assertEqual(self.client.post(url, values).status_code, 409)
        run = AgentRun.objects.create(task=self.task, task_version=0, status=AgentRun.Status.RUNNING)
        values.update(stage_version=self.task.stage_version, acp_selection=Task.AcpSelection.AUTO)
        for status in (AgentRun.Status.RUNNING, AgentRun.Status.INTERRUPTED):
            AgentRun.objects.filter(pk=run.pk).update(status=status)
            self.assertEqual(self.client.post(url, values).status_code, 409)
        self.task.refresh_from_db()
        self.assertEqual(self.task.selected_acp_endpoint_id, self.endpoint.pk)

    def test_acp_validation_keeps_the_bound_settings_form_and_does_not_change_the_task(self):
        AcpEndpoint.objects.filter(pk=self.endpoint.pk).update(enabled=False)
        response = self.client.post(reverse("set_task_acp", args=[self.task.pk]), {
            "version": 0, "stage_version": 0, "acp_selection": Task.AcpSelection.EXPLICIT,
            "selected_acp_endpoint": self.endpoint.pk,
        })
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Select a valid choice", status_code=400)
        self.assertContains(response, "data-settings-errors", status_code=400)
        self.task.refresh_from_db()
        self.assertEqual((self.task.acp_selection, self.task.version, self.task.stage_version),
                         (Task.AcpSelection.AUTO, 0, 0))


class ContentEditorTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(
            title="Work", request="Original request", plan="Original plan",
            stage=Task.Stage.REVIEW, approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        AcpEndpoint.objects.create(name="Worker", worker_id="editor-worker")
        self.wake = self.enterContext(patch("tasks.agent_scheduler.wake_scheduler"))

    def submit(self, field, value):
        self.task.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("edit_task_" + field, args=[self.task.pk]), {
                field: value, "version": self.task.version, "stage_version": self.task.stage_version,
            })

    def test_request_edit_approves_scope_clears_superseded_plan_and_queues_architect(self):
        page = self.client.get(reverse("edit_task_request", args=[self.task.pk]))
        self.assertContains(page, "Send back to architect")
        self.assertEqual(self.submit("request", "Revised request").status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual((self.task.stage, self.task.approval_state, self.task.plan),
                         (Task.Stage.ARCHITECT, Task.ApprovalState.SCOPE_APPROVED, ""))
        run = self.task.runs.get()
        self.assertEqual(run.stage, Task.Stage.ARCHITECT)
        self.assertIn("Revised request", run.request_snapshot)
        self.assertEqual(run.task_version, self.task.version)
        self.assertIn("Original plan", self.task.approvals.get(kind=Approval.Kind.SCOPE).content)
        self.wake.assert_called_once()

    def test_plan_edit_approves_plan_and_queues_development_without_architect(self):
        self.assertEqual(self.submit("plan", "Revised plan").status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual((self.task.stage, self.task.approval_state, self.task.request),
                         (Task.Stage.DEVELOPER, Task.ApprovalState.PLAN_APPROVED, "Original request"))
        run = self.task.runs.get()
        self.assertEqual((run.stage, run.plan_snapshot), (Task.Stage.DEVELOPER, "Revised plan"))
        self.assertEqual(self.task.approvals.get().kind, Approval.Kind.PLAN)
        self.wake.assert_called_once()

    def test_epic_plan_edit_pauses_children_and_queues_breakdown(self):
        self.task.kind = Task.Kind.EPIC
        self.task.stage = Task.Stage.IMPLEMENTATION
        self.task.save()
        child = Task.objects.create(title="Child", request="r", parent=self.task)
        self.assertEqual(self.submit("plan", "Revised Epic plan").status_code, 302)
        self.task.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual(self.task.stage, Task.Stage.BREAKDOWN)
        self.assertEqual(self.task.runs.get().stage, Task.Stage.BREAKDOWN)
        self.assertEqual(child.automatic_pause_reason, EPIC_CHILD_REVISION_PAUSE)

    def test_running_interrupted_and_stale_edits_do_not_change_content_or_start_work(self):
        run = AgentRun.objects.create(task=self.task, task_version=0, status=AgentRun.Status.RUNNING)
        for status in (AgentRun.Status.RUNNING, AgentRun.Status.INTERRUPTED):
            AgentRun.objects.filter(pk=run.pk).update(status=status)
            for field in ("request", "plan"):
                with self.subTest(status=status, field=field):
                    self.assertEqual(self.submit(field, "Rejected edit").status_code, 409)
        AgentRun.objects.filter(pk=run.pk).update(status=AgentRun.Status.ACKNOWLEDGED)
        response = self.client.post(reverse("edit_task_plan", args=[self.task.pk]), {
            "plan": "Stale edit", "version": 99, "stage_version": 0,
        })
        self.assertEqual(response.status_code, 409)
        self.task.refresh_from_db()
        self.assertEqual(self.task.plan, "Original plan")
        self.wake.assert_not_called()

    def test_plan_editor_does_not_approve_an_unapproved_request(self):
        Task.objects.filter(pk=self.task.pk).update(approval_state=Task.ApprovalState.DRAFT, stage=Task.Stage.DRAFT)
        self.assertEqual(self.submit("plan", "New plan").status_code, 409)
        self.assertFalse(self.task.approvals.exists())
        self.assertFalse(self.task.runs.exists())

    def test_unchanged_plan_still_invalidates_old_work_and_resumes(self):
        Task.objects.filter(pk=self.task.pk).update(automatic_gate_returns={"testing": 2})
        self.assertEqual(self.submit("plan", "Original plan").status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual((self.task.version, self.task.stage_version, self.task.work_cycle), (1, 1, 1))
        self.assertEqual(self.task.automatic_gate_returns, {})
        self.assertEqual(self.task.runs.get().stage, Task.Stage.DEVELOPER)

    def test_child_cannot_restart_while_its_epic_is_being_reconciled(self):
        parent = Task.objects.create(title="Epic", request="r", kind=Task.Kind.EPIC, stage=Task.Stage.BREAKDOWN)
        Task.objects.filter(pk=self.task.pk).update(parent=parent)
        self.assertEqual(self.submit("plan", "Original plan").status_code, 409)
        self.task.refresh_from_db()
        self.assertEqual(self.task.work_cycle, 0)
        self.assertFalse(self.task.runs.exists())

    def test_epic_cannot_restart_with_interrupted_child_and_invalid_input_does_not_mutate(self):
        self.task.kind = Task.Kind.EPIC
        self.task.stage = Task.Stage.IMPLEMENTATION
        self.task.save()
        child = Task.objects.create(title="Child", request="r", parent=self.task)
        AgentRun.objects.create(task=child, task_version=0, status=AgentRun.Status.INTERRUPTED)
        self.assertEqual(self.submit("request", "New request").status_code, 409)
        self.assertEqual(self.submit("plan", "  ").status_code, 400)
        self.task.refresh_from_db()
        self.assertEqual((self.task.request, self.task.plan, self.task.version),
                         ("Original request", "Original plan", 0))


class PlanDraftEditorTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(
            title="Work", request="Request", plan="Approved plan",
            stage=Task.Stage.REVIEW, approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        self.url = reverse("update_task_plan", args=[self.task.pk])

    def post(self, plan, **versions):
        return self.client.post(self.url, {
            "plan": plan, "version": versions.get("version", self.task.version),
            "stage_version": versions.get("stage_version", self.task.stage_version),
        })

    def test_edit_page_redirects_and_plan_is_editable_on_task_page(self):
        self.assertRedirects(
            self.client.get(reverse("task_edit", args=[self.task.pk])),
            reverse("task_detail", args=[self.task.pk]),
        )
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(page, f'action="{self.url}#plan"')
        self.assertContains(page, "Saving does not approve the plan")

    def test_saving_or_clearing_plan_preserves_separate_approval(self):
        response = self.post("Revised plan")
        self.assertRedirects(response, reverse("task_detail", args=[self.task.pk]) + "#plan")
        self.task.refresh_from_db()
        self.assertEqual((self.task.plan, self.task.stage, self.task.approval_state),
                         ("Revised plan", Task.Stage.ARCHITECT, Task.ApprovalState.SCOPE_APPROVED))
        self.assertFalse(self.task.approvals.exists())
        self.assertFalse(self.task.runs.exists())
        self.assertEqual(self.post("").status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual(self.task.plan, "")

    def test_stale_and_active_edits_preserve_draft_and_show_error(self):
        response = self.post("Unsaved plan", version=99)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "Unsaved plan", status_code=409)
        self.assertContains(response, "Reload before editing the plan", status_code=409)
        self.assertContains(response, 'name="version" value="99"', status_code=409)
        AgentRun.objects.create(task=self.task, task_version=0, status=AgentRun.Status.RUNNING)
        response = self.post("Another plan")
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "Cannot edit a task while its agent is running", status_code=409)
        self.task.refresh_from_db()
        self.assertEqual(self.task.plan, "Approved plan")

    def test_plan_cannot_be_edited_while_parent_is_being_reconciled(self):
        parent = Task.objects.create(title="Epic", request="r", kind=Task.Kind.EPIC, stage=Task.Stage.BREAKDOWN)
        Task.objects.filter(pk=self.task.pk).update(parent=parent)
        response = self.post("Rejected plan")
        self.assertEqual(response.status_code, 409)
        self.task.refresh_from_db()
        self.assertEqual(self.task.plan, "Approved plan")

    def test_enter_plan_link_targets_main_page_editor(self):
        Task.objects.filter(pk=self.task.pk).update(
            plan="", stage=Task.Stage.ARCHITECT, approval_state=Task.ApprovalState.SCOPE_APPROVED,
        )
        response = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(response, 'href="#edit-plan-draft"')
        self.assertNotContains(response, reverse("task_edit", args=[self.task.pk]))

    def test_requires_post_and_csrf(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(Client(enforce_csrf_checks=True).post(self.url, {
            "plan": "Changed", "version": 0, "stage_version": 0,
        }).status_code, 403)
