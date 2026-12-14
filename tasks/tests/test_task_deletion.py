from unittest.mock import patch

from django.db.models import Q
from django.test import Client, TestCase
from django.urls import reverse

from ..models import (
    ACPUsageSnapshot, AcpEndpoint, AgentLinkProposal, AgentQuestion, AgentRun, Approval, ArchitectCheck, ArchitectCheckDecision,
    ArchitectInvestigation, CommentReceipt, ConversationParticipant, DeferredTask, EpicBreakdownLink, GateDecision, LinkType,
    PermissionRequest, RunEvent, Task, TaskComment, TaskLink, TaskLinkEvent,
)


class TaskDeletionTests(TestCase):
    def setUp(self):
        self.epic = Task.objects.create(title="Epic", request="r", kind=Task.Kind.EPIC)
        self.child = Task.objects.create(title="Child", request="r", parent=self.epic)
        self.grandchild = Task.objects.create(title="Grandchild", request="r", parent=self.child)
        self.other = Task.objects.create(title="Other", request="r")
        self.url = reverse("delete_task", args=[self.epic.pk])

    def preview(self):
        return self.client.get(self.url)

    def delete(self, token=None, **data):
        if token is None:
            token = self.preview().context["token"]
        return self.client.post(self.url, {"token": token, "confirmation": "DELETE", **data})

    def run_for(self, task=None, status=AgentRun.Status.COMPLETED):
        return AgentRun.objects.create(
            task=task, stage=Task.Stage.DEVELOPER if task else AgentRun.PROJECT,
            task_version=0, status=status, request_snapshot="r", plan_snapshot="p",
        )

    def test_settings_offers_confirmation_and_new_task_does_not(self):
        page = self.client.get(reverse("task_detail", args=[self.epic.pk]))
        settings = page.content.decode().split('<div id="settings" data-task-tab-panel>', 1)[1].split(
            '<div id="ai-settings"', 1,
        )[0]
        self.assertIn(f'action="{self.url}"', settings)
        self.assertNotContains(self.client.get(reverse("task_create")), "Delete task")
        page = self.preview()
        self.assertContains(page, f'href="{reverse("task_detail", args=[self.epic.pk])}#settings"')
        self.assertContains(page, f"#{self.epic.pk} Epic")
        self.assertContains(page, f"#{self.child.pk} Child")
        self.assertContains(page, f"#{self.grandchild.pk} Grandchild")
        self.assertContains(page, "Project files are not deleted")
        self.assertTrue(Task.objects.filter(pk=self.epic.pk).exists())

    def test_confirmation_token_and_csrf_are_required(self):
        token = self.preview().context["token"]
        self.assertEqual(Client(enforce_csrf_checks=True).post(self.url, {"token": token, "confirmation": "DELETE"}).status_code, 403)
        self.assertEqual(self.delete(token, confirmation="").status_code, 400)
        self.assertEqual(self.delete("invalid").status_code, 400)
        self.assertEqual(self.client.post(reverse("delete_task", args=[self.other.pk]), {
            "token": token, "confirmation": "DELETE",
        }).status_code, 400)
        self.assertEqual(Task.objects.count(), 4)

    @patch("tasks.dependencies.wake_task")
    def test_deletes_descendants_links_and_supporting_data(self, wake):
        blocks = LinkType.objects.get(is_dependency=True)
        relates = LinkType.objects.get(name="Relates")
        links = [
            TaskLink.objects.create(source=self.child, target=self.other, link_type=blocks),
            TaskLink.objects.create(source=self.other, target=self.epic, link_type=relates),
        ]
        origin = EpicBreakdownLink.objects.create(epic=self.epic, link=links[0])
        survivor = Task.objects.create(title="Survivor", request="r")
        kept_link = TaskLink.objects.create(source=self.other, target=survivor, link_type=relates)
        approval = Approval.objects.create(task=self.epic, kind=Approval.Kind.PLAN, content="approved")
        run = self.run_for(self.child)
        event = RunEvent.objects.create(run=run, kind="message", content="history")
        usage = ACPUsageSnapshot.objects.create(run=run, total_tokens=10)
        question = AgentQuestion.objects.create(run=run, message="?", schema={}, source="turn")
        permission = PermissionRequest.objects.create(run=run, tool_call={}, options=[])
        link_proposal = AgentLinkProposal.objects.create(
            run=run, source=self.child, target=self.other, link_type=relates, source_version=0,
            target_version=0, outward_description="relates to", inward_description="relates to", reason="Related",
        )
        gate = GateDecision.objects.create(
            task=self.other, source_run=run, stage=Task.Stage.TESTING, task_version=0, result=GateDecision.Result.PASSED,
        )
        deferred = DeferredTask.objects.create(task=survivor, source_task=self.child, source_run=run)
        participant = ConversationParticipant.objects.create(task=self.child)
        comment = TaskComment.objects.create(task=self.child, participant=participant, sender="Agent", subject="Note", body="Text")
        receipt = CommentReceipt.objects.create(comment=comment, participant=participant)
        proposal = self.run_for(self.epic)
        check = ArchitectCheck.objects.create(run=proposal, position=1, title="Check", question="?", context="")
        decision = ArchitectCheckDecision.objects.create(proposal_check=check, note="Note", action="note")
        project_run = self.run_for()
        investigation = ArchitectInvestigation.objects.create(proposal_check=check, run=project_run)
        project_event = RunEvent.objects.create(run=project_run, kind="message", content="investigation")

        page = self.preview()
        self.assertContains(page, "2 task links will be removed")
        self.assertContains(page, f"#{self.other.pk} Other")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.delete(page.context["token"])
        self.assertRedirects(response, reverse("task_list"))
        self.assertFalse(Task.objects.filter(pk__in=[self.epic.pk, self.child.pk, self.grandchild.pk]).exists())
        self.assertEqual(Task.objects.filter(pk__in=[self.other.pk, survivor.pk]).count(), 2)
        self.assertFalse(TaskLink.objects.filter(pk__in=[link.pk for link in links]).exists())
        self.assertTrue(TaskLink.objects.filter(pk=kept_link.pk).exists())
        self.assertFalse(TaskLinkEvent.objects.filter(Q(source_id__in=[self.epic.pk, self.child.pk]) | Q(target_id__in=[self.epic.pk, self.child.pk])).exists())
        for obj in (approval, run, event, usage, question, permission, link_proposal, origin, participant, comment, receipt,
                    proposal, check, decision, project_run, investigation, project_event):
            with self.subTest(model=obj.__class__.__name__):
                self.assertFalse(obj.__class__.objects.filter(pk=obj.pk).exists())
        gate.refresh_from_db()
        deferred.refresh_from_db()
        self.assertIsNone(gate.source_run_id)
        self.assertIsNone(deferred.source_task_id)
        self.assertIsNone(deferred.source_run_id)
        wake.assert_called_once_with(self.other.pk)

    @patch("tasks.dependencies.wake_task")
    def test_deleting_child_rechecks_surviving_epic(self, wake):
        Task.objects.filter(pk=self.epic.pk).update(stage=Task.Stage.IMPLEMENTATION)
        url = reverse("delete_task", args=[self.child.pk])
        token = self.client.get(url).context["token"]
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, {"token": token, "confirmation": "DELETE"})
        self.assertEqual(response.status_code, 302)
        self.epic.refresh_from_db()
        self.assertEqual(self.epic.stage_version, 1)
        self.assertFalse(Task.objects.filter(pk__in=[self.child.pk, self.grandchild.pk]).exists())
        wake.assert_called_once_with(self.epic.pk)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_removing_prerequisite_continues_dependent_work(self, wake):
        AcpEndpoint.objects.create(name="Worker", worker_id="delete-test")
        Task.objects.filter(pk=self.other.pk).update(
            approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.DEVELOPER, plan="Plan",
        )
        TaskLink.objects.create(source=self.child, target=self.other, link_type=LinkType.objects.get(is_dependency=True))
        token = self.preview().context["token"]
        with self.captureOnCommitCallbacks(execute=True):
            response = self.delete(token)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.other.runs.get().stage, Task.Stage.DEVELOPER)

    def test_child_cannot_be_deleted_during_parent_run_or_investigation(self):
        url = reverse("delete_task", args=[self.child.pk])
        parent_run = self.run_for(self.epic, AgentRun.Status.RUNNING)
        page = self.client.get(url)
        self.assertContains(page, f"Run #{parent_run.pk}")
        self.assertEqual(self.client.post(url, {"token": page.context["token"], "confirmation": "DELETE"}).status_code, 409)
        parent_run.status = AgentRun.Status.COMPLETED
        parent_run.save(update_fields=["status"])
        check = ArchitectCheck.objects.create(run=parent_run, position=1, title="Check", question="?", context="")
        investigation_run = self.run_for(status=AgentRun.Status.WAITING_ANSWER)
        ArchitectInvestigation.objects.create(proposal_check=check, run=investigation_run)
        page = self.client.get(url)
        self.assertContains(page, f"Run #{investigation_run.pk}")
        self.assertEqual(self.client.post(url, {"token": page.context["token"], "confirmation": "DELETE"}).status_code, 409)
        self.assertTrue(Task.objects.filter(pk=self.child.pk).exists())

    def test_active_and_interrupted_runs_prevent_any_deletion(self):
        for status in (*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED):
            with self.subTest(status=status):
                run = self.run_for(self.grandchild, status)
                page = self.preview()
                self.assertContains(page, "Finish or cancel active runs")
                self.assertContains(page, f"Run #{run.pk}")
                self.assertEqual(self.delete(page.context["token"]).status_code, 409)
                self.assertEqual(Task.objects.count(), 4)
                run.delete()

    def test_active_investigation_prevents_deletion(self):
        proposal = self.run_for(self.epic)
        check = ArchitectCheck.objects.create(run=proposal, position=1, title="Check", question="?", context="")
        investigation_run = self.run_for(status=AgentRun.Status.RUNNING)
        ArchitectInvestigation.objects.create(proposal_check=check, run=investigation_run)
        page = self.preview()
        self.assertContains(page, f"Run #{investigation_run.pk}")
        self.assertEqual(self.delete(page.context["token"]).status_code, 409)
        self.assertTrue(AgentRun.objects.filter(pk=investigation_run.pk).exists())

    def test_changed_children_links_and_runs_require_new_preview(self):
        for change in ("child", "link", "run"):
            with self.subTest(change=change):
                token = self.preview().context["token"]
                if change == "child":
                    extra = Task.objects.create(title="Added", request="r", parent=self.child)
                elif change == "link":
                    extra = TaskLink.objects.create(source=self.epic, target=self.other, link_type=LinkType.objects.get(name="Relates"))
                else:
                    extra = self.run_for(self.child)
                self.assertEqual(self.delete(token).status_code, 409)
                self.assertTrue(Task.objects.filter(pk=self.epic.pk).exists())
                extra.delete()

    def test_errors_roll_back_descendant_deletion(self):
        token = self.preview().context["token"]
        from django.db.models import QuerySet

        original_delete = QuerySet.delete

        def fail_on_parent(queryset):
            if queryset.model is Task and queryset.filter(pk=self.epic.pk).exists():
                raise RuntimeError("delete failed")
            return original_delete(queryset)

        with patch.object(QuerySet, "delete", fail_on_parent), self.assertRaisesMessage(RuntimeError, "delete failed"):
            self.delete(token)
        self.assertEqual(Task.objects.count(), 4)
