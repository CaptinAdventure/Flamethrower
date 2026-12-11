import json
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from ..external_work import ExternalWorkConflict, decide_external_work, propose_external_work
from ..models import AgentRun, Approval, ArchitectCheck, ArchitectInvestigation, ExternalWorkRecord, GateDecision, Task


class ExternalWorkTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(
            title="Feature", request="Build it", plan="Approved plan",
            stage=Task.Stage.DEVELOPER, approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        self.payload = {
            "events": [
                {"stage": "planning", "actor": "Human", "when": "Monday", "description": "Defined the request", "evidence": "Ticket #10"},
                {"stage": "architect", "actor": "External agent", "when": "", "description": "Revised the design", "evidence": "Transcript"},
                {"stage": "developer", "actor": "External agent", "when": "", "description": "Implemented it", "evidence": "Commit abc"},
                {"stage": "testing", "actor": "Human", "when": "", "description": "Ran tests", "evidence": "10 passed"},
            ],
            "testing": {"result": "passed", "evidence": "10 tests passed externally", "waiver": ""},
        }

    def propose(self, source="human"):
        return propose_external_work(self.task.pk, self.task.version, self.task.stage_version, self.payload, submitted_by=source)

    def form_data(self):
        data = {
            "version": self.task.version, "stage_version": self.task.stage_version,
            "events-TOTAL_FORMS": len(self.payload["events"]), "events-INITIAL_FORMS": "0",
            "events-MIN_NUM_FORMS": "1", "events-MAX_NUM_FORMS": "50",
        }
        for stage in ("testing",):
            data.update({f"{stage}_{key}": value for key, value in self.payload[stage].items()})
        for index, event in enumerate(self.payload["events"]):
            data.update({f"events-{index}-{key}": value for key, value in event.items()})
        return data

    def test_ui_proposal_requires_confirmation_and_preserves_external_timeline(self):
        create = reverse("create_external_work", args=[self.task.pk])
        self.assertContains(self.client.get(create), "Record external work")
        response = self.client.post(create, self.form_data())
        self.assertEqual(response.status_code, 302)
        record = ExternalWorkRecord.objects.get()
        self.task.refresh_from_db()
        self.assertEqual((self.task.stage, self.task.finished), (Task.Stage.DEVELOPER, False))
        page = self.client.get(response.url)
        self.assertContains(page, "Revised the design")
        self.assertNotContains(page, "Review result")
        self.assertContains(page, "not independently verified")
        decide_url = reverse("decide_external_work", args=[self.task.pk, record.pk])
        self.assertEqual(Client(enforce_csrf_checks=True).post(decide_url, {"action": "accept"}).status_code, 403)
        self.assertEqual(self.client.post(decide_url, {"action": "accept"}).status_code, 302)
        self.assertEqual(self.client.post(decide_url, {"action": "accept"}).status_code, 409)
        self.task.refresh_from_db()
        record.refresh_from_db()
        self.assertEqual((self.task.stage, self.task.status, self.task.finished), ("finished", "done", True))
        self.assertEqual(record.outcome, "accepted")
        self.assertEqual(record.payload["events"], self.payload["events"])
        self.assertFalse(self.task.runs.exists())
        self.assertEqual(self.task.approval_state, Task.ApprovalState.PLAN_APPROVED)
        self.assertEqual(self.task.gate_decisions.count(), 1)
        testing = self.task.gate_decisions.get(stage=Task.Stage.TESTING)
        self.assertEqual(testing.result, "passed")
        self.assertEqual(testing.recorded_by, "human")
        self.assertIn("does not create agent runs", self.task.approvals.get(kind=Approval.Kind.FINISH).content)
        self.assertContains(self.client.get(reverse("task_detail", args=[self.task.pk])), f"Record #{record.pk}")

    def test_rejects_missing_evidence_and_unverified_waivers(self):
        invalid = self.form_data()
        invalid["testing_result"] = "unverified"
        invalid["testing_waiver"] = ""
        response = self.client.post(reverse("create_external_work", args=[self.task.pk]), invalid)
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "explicit waiver", status_code=400)
        self.assertFalse(ExternalWorkRecord.objects.exists())
        self.assertFalse(GateDecision.objects.exists())

    def test_stale_proposal_can_be_copied_and_edited(self):
        record = self.propose("mcp")
        Task.objects.filter(pk=self.task.pk).update(stage_version=1)
        detail = self.client.get(reverse("external_work_detail", args=[self.task.pk, record.pk]))
        self.assertContains(detail, "The task changed since this proposal")
        copy = self.client.get(reverse("create_external_work", args=[self.task.pk]), {"copy": record.pk})
        self.assertContains(copy, "Revised the design")
        self.assertEqual(copy.context["form"].initial["stage_version"], 1)
        self.assertEqual(copy.context["form"].initial["testing_evidence"], "10 tests passed externally")

    def test_stale_and_active_runs_prevent_confirmation_but_not_rejection(self):
        record = self.propose()
        run = AgentRun.objects.create(
            task=self.task, stage=Task.Stage.DEVELOPER, task_version=0,
            request_snapshot="r", plan_snapshot="p", status=AgentRun.Status.PENDING,
        )
        with self.assertRaisesMessage(ExternalWorkConflict, "active runs"):
            decide_external_work(record.pk, "accept")
        run.status = AgentRun.Status.INTERRUPTED
        run.save(update_fields=["status"])
        with self.assertRaisesMessage(ExternalWorkConflict, "acknowledge"):
            decide_external_work(record.pk, "accept")
        run.status = AgentRun.Status.ACKNOWLEDGED
        run.save(update_fields=["status"])
        Task.objects.filter(pk=self.task.pk).update(stage_version=1)
        with self.assertRaisesMessage(ExternalWorkConflict, "changed"):
            decide_external_work(record.pk, "accept")
        decide_external_work(record.pk, "reject")
        self.task.refresh_from_db()
        self.assertFalse(self.task.finished)
        self.assertFalse(self.task.gate_decisions.exists())

    def test_storage_error_rolls_back_completion_and_gate_decisions(self):
        record = self.propose()
        with patch("tasks.external_work.Approval.objects.create", side_effect=RuntimeError("storage failure")):
            with self.assertRaisesMessage(RuntimeError, "storage failure"):
                decide_external_work(record.pk, "accept")
        record.refresh_from_db()
        self.task.refresh_from_db()
        self.assertEqual(record.outcome, "pending")
        self.assertFalse(self.task.finished)
        self.assertFalse(self.task.gate_decisions.exists())

    def test_active_architect_investigation_also_blocks_confirmation(self):
        architect = AgentRun.objects.create(
            task=self.task, stage=Task.Stage.ARCHITECT, task_version=0,
            request_snapshot="r", plan_snapshot="", status=AgentRun.Status.COMPLETED,
        )
        check = ArchitectCheck.objects.create(run=architect, position=0, title="Check", question="Question?", context="Unknown")
        analyst = AgentRun.objects.create(
            stage=AgentRun.PROJECT, task=None, task_version=0, request_snapshot="Investigate",
            plan_snapshot="", status=AgentRun.Status.RUNNING,
        )
        ArchitectInvestigation.objects.create(proposal_check=check, run=analyst)
        record = self.propose()
        with self.assertRaisesMessage(ExternalWorkConflict, "active runs"):
            decide_external_work(record.pk, "accept")
        self.assertContains(self.client.get(reverse("external_work_detail", args=[self.task.pk, record.pk])), "Finish or cancel active runs")
        analyst.status = AgentRun.Status.ACKNOWLEDGED
        analyst.save(update_fields=["status"])
        decide_external_work(record.pk, "accept")

    def test_import_does_not_invent_plan_approval_and_reopens_at_original_workflow(self):
        Task.objects.filter(pk=self.task.pk).update(stage="draft", approval_state="draft", plan="")
        self.task.refresh_from_db()
        record = self.propose()
        decide_external_work(record.pk, "accept")
        self.task.refresh_from_db()
        self.assertEqual(self.task.approval_state, Task.ApprovalState.DRAFT)
        self.assertFalse(self.task.approvals.filter(kind=Approval.Kind.PLAN).exists())
        response = self.client.post(reverse("reopen_task", args=[self.task.pk]), {
            "version": self.task.version, "stage_version": self.task.stage_version,
        })
        self.assertEqual(response.status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual((self.task.stage, self.task.approval_state, self.task.finished), ("draft", "draft", False))

    @override_settings(LOCAL_API_TOKEN="external-work-test-token")
    def test_mcp_can_only_propose_and_human_confirms(self):
        url = reverse("api_external_work_proposals", args=[self.task.pk])
        data = {
            "version": self.task.version, "stage_version": self.task.stage_version, **self.payload,
        }
        post = lambda values: self.client.post(
            url, data=json.dumps(values), content_type="application/json",
            HTTP_AUTHORIZATION="Bearer external-work-test-token", REMOTE_ADDR="127.0.0.1",
        )
        invalid = {**data, "testing": {**data["testing"], "result": "unverified", "waiver": ""}}
        self.assertEqual(post(invalid).status_code, 400)
        invalid = {**data, "events": [{"stage": "developer", "actor": "Agent", "description": "Work", "unknown": "ignored?"}]}
        self.assertEqual(post(invalid).status_code, 400)
        self.assertFalse(ExternalWorkRecord.objects.exists())
        response = post(data)
        self.assertEqual(response.status_code, 201)
        record = ExternalWorkRecord.objects.get()
        self.assertEqual((record.submitted_by, record.outcome), ("mcp", "pending"))
        self.task.refresh_from_db()
        self.assertFalse(self.task.finished)
        self.assertEqual(response.json()["review_url"], reverse("external_work_detail", args=[self.task.pk, record.pk]))
        self.assertEqual(self.client.post(f"/api/tasks/{self.task.pk}/external-work-proposals/{record.pk}/decide/",
                                          HTTP_AUTHORIZATION="Bearer external-work-test-token").status_code, 404)
        self.assertEqual(self.client.post(reverse("decide_external_work", args=[self.task.pk, record.pk]), {"action": "accept"}).status_code, 302)
        self.assertIn("submitted by mcp", self.task.gate_decisions.get(stage="testing").evidence)

    def test_existing_review_evidence_is_preserved_as_history_not_a_gate(self):
        self.payload["review"] = {
            "result": "unverified", "evidence": "No independent review", "waiver": "Accepted",
        }
        record = self.propose()
        self.assertContains(self.client.get(reverse("external_work_detail", args=[self.task.pk, record.pk])), "No independent review")
        copy = self.client.get(reverse("create_external_work", args=[self.task.pk]), {"copy": record.pk})
        self.assertContains(copy, "Review evidence remains")
        decide_external_work(record.pk, "accept")
        self.assertEqual(record.payload["review"]["evidence"], "No independent review")
        self.assertFalse(self.task.gate_decisions.filter(stage=Task.Stage.REVIEW).exists())
