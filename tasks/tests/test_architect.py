import hashlib
import json
import re
import threading
import time
from acp.schema import NewSessionResponse
from asgiref.sync import async_to_sync
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from .fake_worker import open_test_worker, register_test_presence
from .test_agent import FakeACPServer
from ..models import AcpEndpoint, AgentRun, Approval, DeferredTask, PermissionRequest, RunEvent, Task


class ArchitectWorkflowTests(TestCase):
    def setUp(self):
        self.endpoint = AcpEndpoint.objects.create(name="Test ACP", worker_id="test-12345")
        self.task = Task.objects.create(title="Feature", request="Add the feature")

    def post(self, name, **values):
        return self.client.post(reverse(name, args=[self.task.pk]), values)

    def approve_request(self):
        return self.post("approve_request", version=0, stage_version=0)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_request_approval_is_required_and_invalidated_by_scope_edit(self, worker):
        self.assertEqual(self.post("refine_plan", version=0, stage_version=0).status_code, 409)
        self.assertEqual(self.post("approve_plan", version=0, stage_version=0).status_code, 400)
        self.assertEqual(self.approve_request().status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual((self.task.approval_state, self.task.stage), (Task.ApprovalState.SCOPE_APPROVED, Task.Stage.ARCHITECT))
        self.assertEqual(self.task.approvals.get().kind, Approval.Kind.SCOPE)
        run = self.task.runs.get()
        run.status = AgentRun.Status.ACKNOWLEDGED
        run.save(update_fields=["status"])
        worker.assert_called_once_with()
        self.assertEqual(self.approve_request().status_code, 409)
        response = self.client.post(reverse("task_edit", args=[self.task.pk]), {
            "version": self.task.version, "stage_version": self.task.stage_version,
            "title": self.task.title, "request": "Different request", "plan": "",
        })
        self.assertEqual(response.status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual((self.task.approval_state, self.task.stage), (Task.ApprovalState.DRAFT, Task.Stage.DRAFT))
        self.assertEqual(self.post("refine_plan", version=self.task.version, stage_version=self.task.stage_version).status_code, 409)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_changing_approved_request_pauses_workflow(self, worker):
        self.assertEqual(self.approve_request().status_code, 302)
        self.task.refresh_from_db()
        run = self.task.runs.get()
        run.status = AgentRun.Status.ACKNOWLEDGED
        run.save(update_fields=["status"])
        response = self.client.post(reverse("task_edit", args=[self.task.pk]), {
            "version": self.task.version, "stage_version": self.task.stage_version,
            "title": self.task.title, "request": "Different request", "plan": "",
        })
        self.assertEqual(response.status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual(self.task.approval_state, Task.ApprovalState.DRAFT)
        self.assertIn("changed", self.task.automatic_pause_reason)
        worker.assert_called_once()

    def test_existing_plan_waits_for_approval_without_an_acp_connection(self):
        self.endpoint.delete()
        Task.objects.filter(pk=self.task.pk).update(plan="Manual plan")
        self.assertEqual(self.approve_request().status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual(self.task.approval_state, Task.ApprovalState.SCOPE_APPROVED)
        self.assertEqual(self.task.automatic_pause_reason, "")
        self.assertFalse(self.task.runs.exists())

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_refine_rejects_stale_requests_and_active_runs(self, worker):
        self.approve_request()
        self.task.refresh_from_db()
        self.assertEqual(self.post("refine_plan", version=0, stage_version=0).status_code, 409)
        self.assertEqual(self.task.runs.count(), 1)
        worker.assert_called_once_with()

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_automatic_workflow_starts_architect_and_waits_for_human(self, worker):
        self.assertEqual(self.approve_request().status_code, 302)
        self.task.refresh_from_db()
        run = self.task.runs.get()
        self.assertEqual(run.stage, Task.Stage.ARCHITECT)
        worker.assert_called_once_with()
        run.status = AgentRun.Status.COMPLETED
        run.save()
        RunEvent.objects.create(run=run, kind="message", content="FLAMETHROWER_ARCHITECT_PLAN\nProposed design\nEND_FLAMETHROWER_ARCHITECT_PLAN")
        from ..automation import continue_automatic_run, continue_automatic_task

        continue_automatic_run(run.pk)
        continue_automatic_task(self.task.pk)
        self.task.refresh_from_db()
        self.assertEqual(self.task.approval_state, Task.ApprovalState.SCOPE_APPROVED)
        self.assertEqual(self.task.plan, "")
        self.assertEqual(self.task.runs.count(), 1)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_accepting_current_proposal_approves_plan_and_advances(self, worker):
        self.approve_request()
        self.task.refresh_from_db()
        run = self.task.runs.get()
        run.status = AgentRun.Status.COMPLETED
        run.save(update_fields=["status"])
        RunEvent.objects.create(run=run, kind="message", content="FLAMETHROWER_ARCHITECT_PLAN\nProposed design\nEND_FLAMETHROWER_ARCHITECT_PLAN")
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        form = page.context["architect_form"].initial
        self.assertEqual(self.post("use_architect_plan", **{**form, "report_hash": "0" * 64}).status_code, 409)
        self.assertEqual(self.post("use_architect_plan", **form).status_code, 302)
        self.assertEqual(self.post("use_architect_plan", **form).status_code, 409)
        self.task.refresh_from_db()
        self.assertEqual(self.task.plan, "Proposed design")
        self.assertEqual(self.task.approval_state, Task.ApprovalState.PLAN_APPROVED)
        self.assertEqual(self.task.stage, Task.Stage.DEVELOPER)
        self.assertEqual(list(self.task.approvals.order_by("id").values_list("kind", flat=True)), ["scope", "plan"])
        self.assertEqual(worker.call_args_list, [call(), call()])

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_stale_and_interrupted_proposals_cannot_be_applied(self, worker):
        self.approve_request()
        self.task.refresh_from_db()
        run = self.task.runs.get()
        run.status = AgentRun.Status.INTERRUPTED
        run.save(update_fields=["status"])
        RunEvent.objects.create(run=run, kind="message", content="Draft")
        data = {
            "version": self.task.version, "stage_version": self.task.stage_version, "run_id": run.pk,
            "report_hash": hashlib.sha256(b"Draft").hexdigest(),
        }
        self.assertEqual(self.post("use_architect_plan", **data).status_code, 409)
        run.status = AgentRun.Status.COMPLETED
        run.save()
        Task.objects.filter(pk=self.task.pk).update(version=self.task.version + 1)
        self.assertEqual(self.post("use_architect_plan", **data).status_code, 409)
        self.task.refresh_from_db()
        self.assertEqual(self.task.plan, "")
        worker.assert_called_once_with()

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_unstructured_or_unresolved_report_is_not_a_plan(self, worker):
        self.approve_request()
        self.task.refresh_from_db()
        run = self.task.runs.get()
        run.status = AgentRun.Status.COMPLETED
        run.save(update_fields=["status"])
        RunEvent.objects.create(run=run, kind="message", content="A decision is needed before planning.")
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertIsNone(page.context["architect_form"])
        self.assertEqual(self.post(
            "use_architect_plan", version=self.task.version, stage_version=self.task.stage_version,
            run_id=run.pk, report_hash=hashlib.sha256(b"A decision is needed before planning.").hexdigest(),
        ).status_code, 409)
        worker.assert_called_once_with()

    def proposal(self):
        self.assertEqual(self.approve_request().status_code, 302)
        self.task.refresh_from_db()
        run = self.task.runs.first()
        if run is None:
            run = AgentRun.objects.create(
                task=self.task, stage=Task.Stage.ARCHITECT, task_version=self.task.version,
                request_snapshot=self.task.request, plan_snapshot="", status=AgentRun.Status.COMPLETED,
            )
        else:
            run.status = AgentRun.Status.COMPLETED
            run.save(update_fields=["status"])
        RunEvent.objects.create(run=run, kind="message", content="FLAMETHROWER_ARCHITECT_PLAN\nProposed design\nEND_FLAMETHROWER_ARCHITECT_PLAN")
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        return run, page.context["architect_form"].initial

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_accepting_proposal_starts_developer_automatically(self, worker):
        run, values = self.proposal()
        Task.objects.filter(pk=self.task.pk).update(automatic_pause_reason="Review this proposal.")
        self.assertEqual(self.post("use_architect_plan", **values).status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual((self.task.stage, self.task.approval_state, self.task.automatic_pause_reason), (Task.Stage.DEVELOPER, Task.ApprovalState.PLAN_APPROVED, ""))
        developer = self.task.runs.first()
        self.assertEqual(developer.stage, Task.Stage.DEVELOPER)
        self.assertEqual(developer.plan_snapshot, "Proposed design")
        self.assertEqual(worker.call_args_list, [call(), call()])
        self.assertIn(f"Architect run #{run.pk}", self.task.approvals.get(kind=Approval.Kind.PLAN).content)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_refinement_requires_feedback_and_sends_the_proposal_to_architect(self, worker):
        previous, values = self.proposal()
        self.assertEqual(self.post("refine_architect_plan", **values, feedback=" ").status_code, 400)
        self.assertEqual(self.task.runs.count(), 1)
        self.assertEqual(self.post("refine_architect_plan", **values, feedback="Use a single service boundary.").status_code, 302)
        self.task.refresh_from_db()
        run = self.task.runs.first()
        self.assertEqual((self.task.stage, self.task.approval_state, self.task.plan), (Task.Stage.ARCHITECT, Task.ApprovalState.SCOPE_APPROVED, ""))
        self.assertEqual(run.plan_snapshot, "Proposed design")
        self.assertIn("Use a single service boundary.", run.context_snapshot)
        self.assertIn(f"Architect run #{previous.pk}", run.context_snapshot)
        self.assertEqual(run.stage, Task.Stage.ARCHITECT)
        self.assertFalse(self.task.approvals.filter(kind=Approval.Kind.PLAN).exists())
        self.assertEqual(worker.call_args_list, [call(), call()])
        self.assertEqual(self.post("refine_architect_plan", **values, feedback="Again").status_code, 409)
        self.assertEqual(self.task.runs.count(), 2)

    def test_refinement_without_acp_keeps_feedback_and_does_not_modify_task(self):
        self.endpoint.delete()
        run, values = self.proposal()
        response = self.post("refine_architect_plan", **values, feedback="Reduce the scope.")
        self.assertEqual(response.status_code, 409)
        self.task.refresh_from_db()
        self.assertEqual(self.task.stage_version, values["stage_version"])
        self.assertEqual(self.task.runs.count(), 1)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_abandoning_keeps_history(self, worker):
        run, values = self.proposal()
        Task.objects.filter(pk=self.task.pk).update(automatic_pause_reason="Review this proposal.")
        self.assertEqual(self.post("abandon_architect_plan", **values).status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, Task.Status.ABANDONED)
        self.assertEqual(self.task.request, "Add the feature")
        self.assertEqual(self.task.runs.get().pk, run.pk)
        self.assertEqual(self.task.approvals.count(), 2)
        self.assertFalse(self.task.approvals.filter(kind=Approval.Kind.PLAN).exists())
        self.assertEqual(self.post("abandon_architect_plan", **values).status_code, 409)
        worker.assert_called_once_with()

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_all_proposal_actions_reject_stale_or_tampered_forms(self, worker):
        run, values = self.proposal()
        for action in ("use_architect_plan", "refine_architect_plan", "abandon_architect_plan"):
            for changes in (
                    {"run_id": run.pk + 1}, {"report_hash": "0" * 64},
                    {"version": self.task.version + 1}, {"stage_version": self.task.stage_version + 1},
            ):
                with self.subTest(action=action, changes=changes):
                    self.assertEqual(self.post(action, **{**values, **changes, "feedback": "Change it."}).status_code, 409)
            self.assertEqual(self.client.get(reverse(action, args=[self.task.pk])).status_code, 405)
        self.task.refresh_from_db()
        self.assertEqual((self.task.stage, self.task.status, self.task.plan), (Task.Stage.ARCHITECT, Task.Status.READY, ""))
        self.assertEqual(self.task.runs.count(), 1)
        worker.assert_called_once_with()


class StructuredArchitectTests(TestCase):
    def setUp(self):
        self.endpoint = AcpEndpoint.objects.create(name="ACP", worker_id="test-12345")
        self.task = Task.objects.create(
            title="Feature", request="Implement it", stage=Task.Stage.ARCHITECT,
            approval_state=Task.ApprovalState.SCOPE_APPROVED,
        )
        self.run = AgentRun.objects.create(
            task=self.task, stage=Task.Stage.ARCHITECT, task_version=0,
            request_snapshot=self.task.request, plan_snapshot="", status=AgentRun.Status.RUNNING,
        )
        self.data = {
            "summary": "Use a service", "design": "Build the service.",
            "affected_components": ["Service"], "dependencies": ["Database"],
            "risks": ["Concurrency"], "permissions": ["Read source"],
            "verification": ["Run tests"], "alternatives": ["Inline logic"],
            "diagrams": ["graph TD\n A-->B", "sequenceDiagram\n A->>B: test"],
            "unverified": [{"title": "Locking", "question": "Is the lock safe?", "context": "No evidence yet."}],
        }

    def report(self, data=None):
        return "FLAMETHROWER_ARCHITECT_PLAN_JSON\n" + json.dumps(data or self.data) + "\nEND_FLAMETHROWER_ARCHITECT_PLAN_JSON"

    def finish_proposal(self):
        from ..deferred import complete_run
        RunEvent.objects.create(run=self.run, kind="message", content=self.report())
        complete_run(self.run.pk, "end_turn")
        return self.run.architect_checks.get()

    def form(self):
        return self.client.get(reverse("task_detail", args=[self.task.pk])).context["architect_form"].initial

    def check_url(self, action, check):
        return reverse(action, args=[self.task.pk, check.pk])

    def test_investigation_badges_are_unique_per_check(self):
        from ..models import ArchitectInvestigation

        check = self.finish_proposal()
        urls = [reverse("task_detail", args=[self.task.pk]), reverse("run_activity", args=[self.task.pk, self.run.pk])]

        def assert_badge(label):
            for url in urls:
                page = self.client.get(url)
                for candidate in ("Unresolved", "Running", "In&nbsp;Progress"):
                    self.assertContains(page, f'<span class="badge">{candidate}</span>',
                                        count=int(candidate == label), html=True)

        assert_badge("Unresolved")
        for status, answer in (("running", ""), ("running", ""), ("completed", ""),
                               ("completed", "Evidence"), ("completed", "More evidence")):
            analyst = AgentRun.objects.create(stage="project", task_version=0, status=status, request_snapshot="", plan_snapshot="")
            ArchitectInvestigation.objects.create(proposal_check=check, run=analyst)
            if answer:
                RunEvent.objects.create(run=analyst, kind="message", content=f"FLAMETHROWER_PROJECT_ANSWER\n{answer}\nEND_FLAMETHROWER_PROJECT_ANSWER")
        assert_badge("Running")
        AgentRun.objects.filter(architect_investigation__proposal_check=check, status="running").update(status="completed")
        assert_badge("In&nbsp;Progress")

    def test_json_validation_and_proposal_creation(self):
        from ..recommendations import architect_plan, structured_architect_plan
        self.assertIn("## Affected components", architect_plan(self.report()))
        self.assertIsNotNone(structured_architect_plan(self.report()))
        bad = {**self.data, "verification": "not an array"}
        self.assertEqual(architect_plan(self.report(bad)), "")
        self.assertEqual(architect_plan("FLAMETHROWER_ARCHITECT_PLAN_JSON\n{bad}\nEND_FLAMETHROWER_ARCHITECT_PLAN_JSON"), "")
        self.assertEqual(architect_plan("FLAMETHROWER_ARCHITECT_PLAN\n{legacy text}\nEND_FLAMETHROWER_ARCHITECT_PLAN"), "{legacy text}")
        check = self.finish_proposal()
        self.assertEqual((check.title, check.question, check.resolved), ("Locking", "Is the lock safe?", False))
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        for text in ("Affected components", "Dependencies", "Risks", "Permissions", "Verification",
                     "Alternatives", "Is the lock safe?", "This plan has unresolved checks"):
            self.assertContains(page, text)
        url = reverse("architect_check_detail", args=[self.task.pk, check.pk])
        self.assertContains(page, f'href="{url}"')
        self.assertNotContains(page, "Ask a sub-analyst")
        self.assertNotIn("No evidence yet.", page.context["architect_proposal"])
        self.assertContains(page, "<h3>Unverified checks</h3>", count=1, html=True)
        detail = self.client.get(url)
        self.assertContains(detail, "No evidence yet.")
        self.assertContains(detail, "Ask a sub-analyst")
        other = Task.objects.create(title="Other", request="Other request")
        self.assertEqual(self.client.get(reverse("architect_check_detail", args=[other.pk, check.pk])).status_code, 404)

    def test_diagrams_are_optional(self):
        from ..recommendations import architect_plan, parse_architect_plan

        for diagrams in ([], ["graph TD\n A-->B"], self.data["diagrams"]):
            with self.subTest(diagrams=diagrams):
                data = {**self.data, "diagrams": diagrams}
                self.assertEqual(parse_architect_plan(self.report(data)), (data, ""))
                self.assertEqual("## Diagrams" in architect_plan(self.report(data)), bool(diagrams))

    def test_copy_control_contains_complete_source_markdown_safely(self):
        from ..recommendations import architect_plan
        self.data["design"] = 'Literal </script> and "quotes".'
        self.finish_proposal()
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(page, 'aria-label="Copy proposed plan markdown"')
        match = re.search(
            r'<script id="architect-proposal-source" type="application/json">(.*?)</script>',
            page.content.decode(), re.DOTALL,
        )
        self.assertIsNotNone(match)
        source = json.loads(match.group(1))
        self.assertEqual(source, architect_plan(self.report()))
        self.assertIn("## Unverified checks", source)
        self.assertNotIn("</script>", match.group(1))

    def test_json_framing_tolerates_adjacent_marker_and_fence_and_explains_rejections(self):
        from ..recommendations import parse_architect_plan
        body = json.dumps(self.data)
        start, end = "FLAMETHROWER_ARCHITECT_PLAN_JSON", "END_FLAMETHROWER_ARCHITECT_PLAN_JSON"
        for text in (
                f"Done.\n{start}\n{body}{end}",
                f"{start}\n```json\n{body}\n```\n{end}\n",
        ):
            self.assertEqual(parse_architect_plan(text), (self.data, ""))
        self.assertEqual(parse_architect_plan("No plan here."), (None, ""))
        cases = {
            f"{start}\n{body}\n{end}\n{start}\n{body}\n{end}": "found 2 start and 2 end markers",
            f"{start}\n{body}\n{end}\nThanks!": "Put nothing after",
            f"{start}\n{{\"summary\": }}\n{end}": "not valid JSON: Expecting value at line 1",
            self.report({key: value for key, value in self.data.items() if key != "risks"}): "Missing fields: risks",
            self.report({**self.data, "diagrams": ["graph TD\n A-->B"] * 3}): "at most two",
            self.report({**self.data, "diagrams": [""]}): "at most two",
        }
        for text, reason in cases.items():
            plan, error = parse_architect_plan(text)
            self.assertIsNone(plan)
            self.assertIn(reason, error)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_running_investigation_marks_check_in_current_and_historic_views(self, wake):
        check = self.finish_proposal()
        self.assertEqual(self.client.post(self.check_url("investigate_architect_check", check), self.form()).status_code, 302)
        analyst = check.investigations.get().run
        urls = [
            reverse("task_detail", args=[self.task.pk]),
            reverse("run_activity", args=[self.task.pk, self.run.pk]),
        ]
        for status, expected in ((AgentRun.Status.PENDING, False), (AgentRun.Status.RUNNING, True),
                                 (AgentRun.Status.COMPLETED, False)):
            AgentRun.objects.filter(pk=analyst.pk).update(status=status)
            for url in urls:
                page = self.client.get(url)
                self.assertEqual(b'class="architect-check-row unresolved running"' in page.content, expected)
            detail = self.client.get(reverse("architect_check_detail", args=[self.task.pk, check.pk]))
            self.assertEqual(b'class="card unresolved running"' in detail.content, expected)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_investigation_human_decisions_and_approval_preserve_evidence(self, wake):
        check = self.finish_proposal()
        values = self.form()
        url = self.check_url("investigate_architect_check", check)
        response = self.client.post(url, {**values, "direction": "Inspect locking"})
        self.assertRedirects(response, reverse("architect_check_detail", args=[self.task.pk, check.pk]))
        investigation = check.investigations.get()
        analyst = investigation.run
        self.assertIsNone(analyst.task_id)
        self.assertEqual(analyst.stage, AgentRun.PROJECT)
        self.assertIn("Is the lock safe?", analyst.initial_prompt)
        self.assertIn("Inspect locking", analyst.initial_prompt)
        self.assertIn("Do not modify project files", analyst.initial_prompt)
        self.assertEqual(self.client.post(url, values).status_code, 409)
        pending_values = self.form()
        self.assertEqual(self.client.post(url, pending_values).status_code, 409)
        RunEvent.objects.create(run=analyst, kind="message", content="FLAMETHROWER_PROJECT_ANSWER\nFound lock contention.\nEND_FLAMETHROWER_PROJECT_ANSWER")
        AgentRun.objects.filter(pk=analyst.pk).update(status=AgentRun.Status.COMPLETED)
        self.assertEqual(self.client.post(reverse("use_architect_plan", args=[self.task.pk]), pending_values).status_code, 409)
        check.refresh_from_db()
        self.assertFalse(check.resolved)
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(self.client.get(reverse("architect_check_detail", args=[self.task.pk, check.pk])), "Found lock contention.")
        values = page.context["architect_form"].initial
        note_url = self.check_url("update_architect_check", check)
        response = self.client.post(note_url, {**values, "action": "resolve", "note": "Accepted after review."})
        self.assertRedirects(response, reverse("architect_check_detail", args=[self.task.pk, check.pk]))
        self.assertEqual(self.client.post(note_url, {**values, "action": "reopen", "note": "Stale"}).status_code, 409)
        check.refresh_from_db()
        self.assertTrue(check.resolved)
        values = self.form()
        self.assertEqual(self.client.post(reverse("use_architect_plan", args=[self.task.pk]), values).status_code, 302)
        self.task.refresh_from_db()
        self.assertIn("Found lock contention.", self.task.plan)
        self.assertIn("Accepted after review.", self.task.plan)
        self.assertIn("resolved by human", self.task.plan)
        self.assertIn("not independently verified", self.task.plan)
        historic = self.client.get(reverse("run_activity", args=[self.task.pk, self.run.pk]))
        self.assertContains(historic, reverse("architect_check_detail", args=[self.task.pk, check.pk]))
        detail = self.client.get(reverse("architect_check_detail", args=[self.task.pk, check.pk]))
        self.assertContains(detail, "Accepted after review.")
        self.assertContains(detail, "past proposal and is read-only")
        self.assertNotContains(detail, "Ask a sub-analyst")
        self.assertNotContains(detail, "Add human input or change status")
        wake.assert_called()

    def test_human_can_reopen_a_resolved_check(self):
        check = self.finish_proposal()
        url = self.check_url("update_architect_check", check)
        self.assertEqual(self.client.post(url, {
            **self.form(), "action": "resolve", "note": "Reviewed.",
        }).status_code, 302)
        self.assertEqual(self.client.post(url, {
            **self.form(), "action": "reopen", "note": "New evidence.",
        }).status_code, 302)
        check.refresh_from_db()
        self.assertFalse(check.resolved)
        self.assertEqual(list(check.decisions.values_list("action", flat=True)), ["resolve", "reopen"])
        self.assertContains(self.client.get(reverse("architect_check_detail", args=[self.task.pk, check.pk])), "New evidence.")

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_refinement_receives_notes_and_unresolved_acceptance_is_allowed(self, wake):
        check = self.finish_proposal()
        values = self.form()
        self.assertEqual(self.client.post(self.check_url("update_architect_check", check), {
            **values, "action": "note", "note": "Consider interrupt safety.",
        }).status_code, 302)
        values = self.form()
        self.assertEqual(self.client.post(reverse("refine_architect_plan", args=[self.task.pk]), {
            **values, "feedback": "Revise the design.",
        }).status_code, 302)
        refined = self.task.runs.first()
        self.assertIn("Consider interrupt safety.", refined.context_snapshot)
        self.assertIn("unresolved", refined.context_snapshot)
        self.assertEqual(self.run.architect_checks.count(), 1)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_unresolved_checks_warn_but_do_not_block_approval(self, wake):
        self.finish_proposal()
        values = self.form()
        self.assertEqual(self.client.post(reverse("use_architect_plan", args=[self.task.pk]), values).status_code, 302)
        self.task.refresh_from_db()
        self.assertIn("Locking (unresolved)", self.task.plan)


class ArchitectAnalystProtocolTests(TransactionTestCase):
    def setUp(self):
        discovery = patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
        discovery.start()
        self.addCleanup(discovery.stop)

    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_investigation_runs_independently_and_retains_its_answer(self, wake):
        from ..agent import run_agent, save_event
        from ..agent_scheduler import claim_next_run
        from ..deferred import complete_run

        endpoint = AcpEndpoint.objects.create(name="ACP", worker_id="test-12345")
        register_test_presence(endpoint)
        task = Task.objects.create(title="Feature", request="Build it", stage="architect", approval_state="scope_approved")
        architect = AgentRun.objects.create(
            task=task, stage="architect", task_version=0, request_snapshot="Build it",
            plan_snapshot="", status="running",
        )
        data = {
            "summary": "Summary", "design": "Design", "affected_components": [], "dependencies": [],
            "risks": [], "permissions": [], "verification": [], "alternatives": [],
            "diagrams": ["graph TD\n A-->B", "graph TD\n B-->C"],
            "unverified": [{"title": "Check", "question": "Does it work?", "context": "Unknown"}],
        }
        RunEvent.objects.create(run=architect, kind="message", content=(
                "FLAMETHROWER_ARCHITECT_PLAN_JSON\n" + json.dumps(data) + "\nEND_FLAMETHROWER_ARCHITECT_PLAN_JSON"
        ))
        complete_run(architect.pk, "end_turn")
        check = architect.architect_checks.get()
        values = self.client.get(reverse("task_detail", args=[task.pk])).context["architect_form"].initial
        self.assertEqual(self.client.post(reverse("investigate_architect_check", args=[task.pk, check.pk]), values).status_code, 302)
        run = claim_next_run()
        self.assertEqual(run.pk, check.investigations.get().run_id)
        connection = MagicMock()
        connection.initialize = AsyncMock(return_value=SimpleNamespace(
            protocol_version=1, agent_capabilities=SimpleNamespace(session_capabilities=None),
        ))
        connection.new_session = AsyncMock(return_value=NewSessionResponse(session_id="analyst-session"))
        connection.close = AsyncMock()
        connection.cancel = AsyncMock()

        async def prompt(**kwargs):
            await save_event(run.pk, "message", "FLAMETHROWER_PROJECT_ANSWER\nEvidence found.\nEND_FLAMETHROWER_PROJECT_ANSWER")
            return SimpleNamespace(stop_reason="end_turn", usage=None)

        connection.prompt = AsyncMock(side_effect=prompt)
        writer = MagicMock()
        writer.wait_closed = AsyncMock()
        with patch("tasks.agent.open_worker", new=AsyncMock(return_value=(object(), writer))), \
                patch("tasks.agent.connect_worker", return_value=connection):
            async_to_sync(run_agent)(run.pk, run.initial_prompt, endpoint.pk, run.stage)
        run.refresh_from_db()
        check.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.COMPLETED, run.error)
        self.assertFalse(check.resolved)
        self.assertContains(self.client.get(reverse("architect_check_detail", args=[task.pk, check.pk])), "Evidence found.")
        self.assertContains(self.client.get(reverse("project_run_detail", args=[run.pk])), "Architect investigation")

    def test_rejected_plan_block_is_retried_once_with_the_reason(self):
        from ..agent import run_agent, save_event

        endpoint = AcpEndpoint.objects.create(name="ACP", worker_id="test-12345")
        presence = register_test_presence(endpoint)
        task = Task.objects.create(title="Feature", request="Build it", stage="architect", approval_state="scope_approved")
        run = AgentRun.objects.create(
            task=task, stage="architect", task_version=0, request_snapshot="Build it", plan_snapshot="", status="running",
            worker_instance_id=presence.instance_id,
        )
        data = {
            "summary": "Summary", "design": "Design", "affected_components": [], "dependencies": [],
            "risks": [], "permissions": [], "verification": [], "alternatives": [],
            "diagrams": ["graph TD\n A-->B", "graph TD\n B-->C"], "unverified": [],
        }
        replies = [
            "FLAMETHROWER_ARCHITECT_PLAN_JSON\n" + json.dumps({**data, "diagrams": [""]}) + "\nEND_FLAMETHROWER_ARCHITECT_PLAN_JSON",
            "FLAMETHROWER_ARCHITECT_PLAN_JSON\n" + json.dumps(data) + "END_FLAMETHROWER_ARCHITECT_PLAN_JSON",
        ]
        prompts = []
        connection = MagicMock()
        connection.initialize = AsyncMock(return_value=SimpleNamespace(
            protocol_version=1, agent_capabilities=SimpleNamespace(session_capabilities=None),
        ))
        connection.new_session = AsyncMock(return_value=NewSessionResponse(session_id="architect-session"))
        connection.close = AsyncMock()
        connection.cancel = AsyncMock()

        async def prompt(**kwargs):
            prompts.append(kwargs["prompt"][0].text)
            await save_event(run.pk, "message", replies[len(prompts) - 1])
            return SimpleNamespace(stop_reason="end_turn", usage=None)

        connection.prompt = AsyncMock(side_effect=prompt)
        writer = MagicMock()
        writer.wait_closed = AsyncMock()
        with patch("tasks.agent.open_worker", new=AsyncMock(return_value=(object(), writer))), \
                patch("tasks.agent.connect_worker", return_value=connection):
            async_to_sync(run_agent)(run.pk, "Design it", endpoint.pk, run.stage)
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.COMPLETED, run.error)
        self.assertEqual(len(prompts), 2)
        self.assertIn("at most two non-empty Mermaid sources", prompts[1])
        self.assertTrue(run.events.filter(kind="status", content__startswith="Architect plan block rejected:").exists())


class ArchitectInvestigationSchedulingTests(TransactionTestCase):
    @patch("tasks.agent_scheduler.wake_scheduler")
    def test_pending_investigation_is_cancelled_when_proposal_is_superseded(self, wake):
        from ..agent_scheduler import claim_next_run
        from ..deferred import complete_run

        AcpEndpoint.objects.create(name="ACP", worker_id="test-12345")
        task = Task.objects.create(title="Feature", request="Build it", stage="architect", approval_state="scope_approved")
        architect = AgentRun.objects.create(
            task=task, stage="architect", task_version=0, request_snapshot="Build it",
            plan_snapshot="", status="running",
        )
        data = {
            "summary": "Summary", "design": "Design", "affected_components": [], "dependencies": [],
            "risks": [], "permissions": [], "verification": [], "alternatives": [],
            "diagrams": ["graph TD\n A-->B", "graph TD\n B-->C"],
            "unverified": [{"title": "Check", "question": "Does it work?", "context": "Unknown"}],
        }
        RunEvent.objects.create(run=architect, kind="message", content=(
                "FLAMETHROWER_ARCHITECT_PLAN_JSON\n" + json.dumps(data) + "\nEND_FLAMETHROWER_ARCHITECT_PLAN_JSON"
        ))
        complete_run(architect.pk, "end_turn")
        check = architect.architect_checks.get()
        values = self.client.get(reverse("task_detail", args=[task.pk])).context["architect_form"].initial
        self.client.post(reverse("investigate_architect_check", args=[task.pk, check.pk]), values)
        run = check.investigations.get().run
        Task.objects.filter(pk=task.pk).update(stage=Task.Stage.DEVELOPER)
        self.assertIsNone(claim_next_run())
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.Status.CANCELLED)
        self.assertIn("no longer current", run.error)


class ArchitectAcpIntegrationTests(TransactionTestCase):
    def setUp(self):
        from ..agent_scheduler import start_scheduler, wake_scheduler

        discovery = patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
        discovery.start()
        self.addCleanup(discovery.stop)
        patcher = patch("tasks.agent.open_worker", new=open_test_worker)
        patcher.start()
        self.addCleanup(patcher.stop)
        stop, thread = start_scheduler()

        def stop_scheduler():
            stop.set()
            wake_scheduler()
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())

        self.addCleanup(stop_scheduler)

    def wait_for_worker(self, run):
        worker = next(
            (thread for thread in threading.enumerate() if thread.name == f"agent-run-{run.pk}"),
            None,
        )
        if worker:
            worker.join(timeout=10)
            self.assertFalse(worker.is_alive())

    def endpoint(self, port):
        endpoint = AcpEndpoint.objects.create(name="Integration ACP", worker_id=f"test-{port}")
        register_test_presence(endpoint)
        return endpoint

    def test_acp_proposal_can_be_reviewed_and_approved(self):
        message = "FLAMETHROWER_ARCHITECT_PLAN\nImplement the approved request.\nEND_FLAMETHROWER_ARCHITECT_PLAN"
        server = FakeACPServer(message=message)
        server.start()
        self.endpoint(server.port)
        task = Task.objects.create(title="Change", request="A request")
        self.assertEqual(self.client.post(reverse("approve_request", args=[task.pk]), {
            "version": 0, "stage_version": 0,
        }).status_code, 302)
        deadline = time.monotonic() + 10
        while not PermissionRequest.objects.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        permission = PermissionRequest.objects.get()
        self.assertEqual(self.client.post(reverse("resolve_permission", args=[permission.pk]), {"option": "no"}).status_code, 302)
        while not AgentRun.objects.filter(status=AgentRun.Status.COMPLETED).exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(AgentRun.objects.filter(status=AgentRun.Status.COMPLETED).exists())
        self.wait_for_worker(task.runs.first())
        page = self.client.get(reverse("task_detail", args=[task.pk]))
        AcpEndpoint.objects.filter(worker_id=f"test-{server.port}").update(enabled=False)
        self.assertEqual(self.client.post(reverse("use_architect_plan", args=[task.pk]), page.context["architect_form"].initial).status_code, 302)
        task.refresh_from_db()
        self.assertEqual(task.plan, "Implement the approved request.")
        self.assertEqual(task.stage, Task.Stage.DEVELOPER)
        self.assertEqual(task.approval_state, Task.ApprovalState.PLAN_APPROVED)
        self.wait_for_worker(task.runs.first())
        server.thread.join(timeout=5)
        self.assertIsNone(server.error)
        task.refresh_from_db()
        self.assertEqual((task.approval_state, task.stage), (Task.ApprovalState.PLAN_APPROVED, Task.Stage.DEVELOPER))

    def test_architect_session_returns_proposal_without_creating_tasks(self):
        message = (
            'FLAMETHROWER_DEFERRED_TASKS\n{"tasks":[{"title":"Unexpected","request":"No"}]}\n'
            'END_FLAMETHROWER_DEFERRED_TASKS\n\n'
            'FLAMETHROWER_ARCHITECT_PLAN\nProposed design\nEND_FLAMETHROWER_ARCHITECT_PLAN'
        )
        server = FakeACPServer(message=message)
        server.start()
        self.endpoint(server.port)
        task = Task.objects.create(title="Change", request="A request", approval_state=Task.ApprovalState.SCOPE_APPROVED, stage=Task.Stage.ARCHITECT)
        self.assertEqual(self.client.post(reverse("refine_plan", args=[task.pk]), {"version": 0, "stage_version": 0}).status_code, 302)
        deadline = time.monotonic() + 10
        while not PermissionRequest.objects.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        permission = PermissionRequest.objects.get()
        self.assertEqual(self.client.post(reverse("resolve_permission", args=[permission.pk]), {"option": "no"}).status_code, 302)
        while not AgentRun.objects.filter(status=AgentRun.Status.COMPLETED).exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(AgentRun.objects.filter(status=AgentRun.Status.COMPLETED).exists())
        self.wait_for_worker(task.runs.first())
        server.thread.join(timeout=5)
        self.assertIsNone(server.error)
        self.assertIn("Act as Architect", server.prompt)
        self.assertIn("Do not implement", server.prompt)
        self.assertNotIn("\n\nAPPROVED PLAN:\n", server.prompt)
        self.assertFalse(DeferredTask.objects.exists())
        task.refresh_from_db()
        self.assertEqual(task.plan, "")
