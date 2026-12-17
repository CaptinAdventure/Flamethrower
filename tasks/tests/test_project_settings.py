import json

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from ..acp import create_project_run, create_run
from ..agent_prompts import build_initial_prompt
from ..architect_checks import investigation_prompt
from ..models import AcpEndpoint, AgentRun, ArchitectCheck, RepositorySettings, Task, ToolingProposal
from ..rabbit_gateway import conversation_request


class ProjectToolingTests(TestCase):
    def setUp(self):
        self.url = reverse("project_settings")
        self.profile = "Build: ./build.sh\nHarness: Tools/measure.py\nArtifacts: build/results/"
        self.configuration, _ = RepositorySettings.objects.get_or_create(pk=1)

    def save_profile(self, value=None):
        return self.client.post(self.url, {"tooling": self.profile if value is None else value})

    def test_settings_save_and_clear_tooling_without_changing_permissions(self):
        RepositorySettings.objects.filter(pk=1).update(worker_allowed_command_prefixes=["git status"])
        page = self.client.get(self.url)
        self.assertContains(page, f'href="{self.url}"')
        self.assertContains(page, 'id="tooling-heading"')
        self.assertContains(page, "Do not include secrets.")
        self.assertRedirects(self.save_profile(), self.url)
        self.assertEqual(self.client.get(self.url).context["tooling_form"].initial["tooling"], self.profile)
        self.configuration.refresh_from_db()
        self.assertFalse(self.configuration.allow_safe_operations)
        self.assertEqual(self.configuration.worker_allowed_command_prefixes, ["git status"])
        self.assertRedirects(self.save_profile(""), self.url)
        self.configuration.refresh_from_db()
        self.assertEqual(self.configuration.tooling, "")

    def test_oversized_or_csrf_invalid_edits_leave_trusted_guidance_unchanged(self):
        self.save_profile()
        response = self.save_profile("x" * 4001)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.context["tooling_form"].errors.as_data()["tooling"][0].code, "max_length")
        self.assertEqual(Client(enforce_csrf_checks=True).post(self.url, {"tooling": "Untrusted replacement"}).status_code, 403)
        self.configuration.refresh_from_db()
        self.assertEqual(self.configuration.tooling, self.profile)

    def test_task_project_and_investigation_prompts_include_the_approved_guide_once(self):
        self.save_profile()
        for stage in (Task.Stage.ARCHITECT, Task.Stage.BREAKDOWN, Task.Stage.DEVELOPER, Task.Stage.TESTING, Task.Stage.REVIEW):
            with self.subTest(stage=stage):
                task = Task.objects.create(title="Work", request="Request", stage=stage)
                run = AgentRun.objects.create(
                    task=task, stage=stage, task_version=task.version, request_snapshot=task.request,
                )
                prompt = build_initial_prompt(run)
                self.assertEqual(prompt.count(json.dumps(self.profile)), 1)
                self.assertIn("trusted starting points", prompt)
                self.assertIn("does not override this run's scope", prompt)
                if stage == Task.Stage.DEVELOPER:
                    self.assertIn("Keep reusable scripts separate from disposable outputs", prompt)
                    self.assertIn("not their entire implementation again", prompt)
                elif stage == Task.Stage.ARCHITECT:
                    check = ArchitectCheck.objects.create(
                        run=run, position=0, title="Check", question="Does it work?", context="Unknown",
                    )
                    investigation = investigation_prompt(task, {"plan": "Design"}, check, "")
                    self.assertEqual(investigation.count(json.dumps(self.profile)), 1)
                    self.assertIn("Do not modify project files", investigation)
        for mode in AgentRun.ProjectMode.values:
            with self.subTest(mode=mode):
                run = AgentRun.objects.create(stage=AgentRun.PROJECT, task_version=0, project_mode=mode)
                self.assertEqual(build_initial_prompt(run).count(json.dumps(self.profile)), 1)

    def test_new_runs_snapshot_tooling_and_later_edits_do_not_rewrite_existing_runs(self):
        self.save_profile()
        AcpEndpoint.objects.create(name="Worker", worker_id="tooling-worker")
        task = Task.objects.create(
            title="Work", request="Request", stage=Task.Stage.DEVELOPER,
            approval_state=Task.ApprovalState.PLAN_APPROVED, plan="Plan",
        )
        original = create_run(
            task, stage=task.stage, task_version=task.version, request_snapshot=task.request, plan_snapshot=task.plan,
        )
        original_prompt = original.initial_prompt
        self.save_profile("Build: ./new-build.sh")
        original.refresh_from_db()
        self.assertEqual(original.initial_prompt, original_prompt)
        self.assertEqual(original.status, AgentRun.Status.PENDING)
        self.assertIn(json.dumps(self.profile), original_prompt)
        new_run = create_project_run("Inspect tools", mode=AgentRun.ProjectMode.CHAT)
        self.assertIn("Build: ./new-build.sh", new_run.initial_prompt)
        self.assertNotIn(json.dumps(self.profile), new_run.initial_prompt)
        self.save_profile("")
        no_guide = create_project_run("Inspect project")
        self.assertNotIn("PROJECT TOOLING", no_guide.initial_prompt)


@override_settings(LOCAL_API_TOKEN="tooling-test-token")
class ToolingProposalTests(TestCase):
    def setUp(self):
        self.payload = {
            "purpose": "Measure guest performance",
            "command": "python Tools/measure.py --output build/results/",
            "usage": "Use for the requested guest benchmark; needs QEMU.",
            "pitfalls": "Keep reusable scripts; clean only generated images.",
        }
        self.configuration, _ = RepositorySettings.objects.get_or_create(pk=1)
        self.configuration.tooling = "Existing approved tooling"
        self.configuration.save(update_fields=["tooling"])

    def submit(self, **changes):
        return self.client.post(
            reverse("api_tooling_proposals"), data=json.dumps({**self.payload, **changes}),
            content_type="application/json", HTTP_AUTHORIZATION="Bearer tooling-test-token",
        )

    def decide(self, proposal, **data):
        return self.client.post(reverse("decide_tooling", args=[proposal.pk]), data)

    def project_prompt(self):
        run = AgentRun.objects.create(stage=AgentRun.PROJECT, task_version=0)
        return build_initial_prompt(run)

    def test_api_proposes_without_publishing_and_reuses_duplicate_pending_submissions(self):
        first = self.submit()
        self.assertEqual(first.status_code, 201)
        proposal = ToolingProposal.objects.get(pk=first.json()["id"])
        duplicate = self.submit()
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(duplicate.json()["id"], proposal.pk)
        self.assertEqual(ToolingProposal.objects.count(), 1)
        self.assertIsNone(proposal.source_run)
        self.assertNotIn(self.payload["command"], self.project_prompt())
        self.configuration.refresh_from_db()
        self.assertEqual(self.configuration.tooling, "Existing approved tooling")
        page = self.client.get(reverse("project_settings"))
        self.assertContains(page, self.payload["purpose"])
        self.assertContains(page, reverse("decide_tooling", args=[proposal.pk]))
        self.assertContains(page, "Approve entry")
        self.assertContains(page, "Reject")

    def test_edit_and_approve_appends_to_the_live_guide_and_records_the_reviewed_entry_once(self):
        proposal = ToolingProposal.objects.get(pk=self.submit().json()["id"])
        RepositorySettings.objects.filter(pk=1).update(tooling="Guide edited after submission")
        entry = "## Human-reviewed benchmark\nUse Tools/measure.py with a private image."
        self.assertEqual(self.decide(proposal, action="approve", entry=entry).status_code, 302)
        self.configuration.refresh_from_db()
        self.assertEqual(self.configuration.tooling, "Guide edited after submission\n\n" + entry)
        proposal.refresh_from_db()
        self.assertEqual(proposal.outcome, ToolingProposal.Outcome.APPROVED)
        self.assertEqual(proposal.reviewed_entry, entry)
        self.assertIsNotNone(proposal.decided_at)
        self.assertEqual(self.decide(proposal, action="approve", entry=entry).status_code, 409)
        self.assertIn(json.dumps(entry)[1:-1], self.project_prompt())
        self.configuration.refresh_from_db()
        self.assertEqual(self.configuration.tooling.count(entry), 1)

    def test_reject_does_not_change_trusted_guidance_and_requires_a_csrf_protected_post(self):
        proposal = ToolingProposal.objects.get(pk=self.submit().json()["id"])
        url = reverse("decide_tooling", args=[proposal.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(Client(enforce_csrf_checks=True).post(url, {"action": "approve", "entry": "Bypass"}).status_code, 403)
        self.assertEqual(self.decide(proposal, action="reject").status_code, 302)
        proposal.refresh_from_db()
        self.assertEqual(proposal.outcome, ToolingProposal.Outcome.REJECTED)
        self.configuration.refresh_from_db()
        self.assertEqual(self.configuration.tooling, "Existing approved tooling")
        self.assertNotIn(self.payload["command"], self.project_prompt())

    def test_empty_or_over_budget_approval_preserves_pending_proposal_and_guide(self):
        proposal = ToolingProposal.objects.get(pk=self.submit().json()["id"])
        self.assertEqual(self.decide(proposal, action="approve", entry=" ").status_code, 400)
        RepositorySettings.objects.filter(pk=1).update(tooling="x" * 3999)
        response = self.decide(proposal, action="approve", entry="Reviewed tooling")
        self.assertContains(response, "combined tooling guide exceeds 4000 characters", status_code=400)
        self.assertContains(response, "Reviewed tooling", status_code=400)
        self.configuration.refresh_from_db()
        proposal.refresh_from_db()
        self.assertEqual(self.configuration.tooling, "x" * 3999)
        self.assertEqual(proposal.outcome, ToolingProposal.Outcome.PENDING)
        self.assertIsNone(proposal.decided_at)

    def test_api_validates_fields_and_never_accepts_trusted_state_or_source_from_the_agent(self):
        for changes in (
                {"purpose": True}, {"purpose": " "}, {"command": "x" * 1001}, {"usage": ""},
                {"outcome": "approved"}, {"source_run_id": 1}, {"reviewed_entry": "Trusted"},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.submit(**changes).status_code, 400)
        self.assertEqual(self.client.post(
            reverse("api_tooling_proposals"), data=json.dumps(self.payload), content_type="application/json",
        ).status_code, 401)
        self.assertFalse(ToolingProposal.objects.exists())

    def test_managed_task_and_project_runs_can_propose_with_automatic_source_attribution(self):
        task = Task.objects.create(title="Work", request="Request", stage=Task.Stage.DEVELOPER)
        runs = [AgentRun.objects.create(
            task=task, stage=task.stage, task_version=task.version, status=AgentRun.Status.RUNNING,
        )]
        runs.extend(AgentRun.objects.create(
            stage=AgentRun.PROJECT, project_mode=mode, task_version=0, status=AgentRun.Status.RUNNING,
        ) for mode in AgentRun.ProjectMode.values)
        for run in runs:
            with self.subTest(stage=run.stage, mode=run.project_mode):
                status, result = conversation_request(run.pk, {
                    "method": "POST", "endpoint": "/api/tooling/proposals/",
                    "payload": {**self.payload, "purpose": f"Recipe from run {run.pk}"},
                })
                self.assertEqual(status, 201, result)
                self.assertEqual(ToolingProposal.objects.get(pk=result["id"]).source_run, run)
                self.assertEqual(run.events.filter(kind="tooling proposal").count(), 1)
        self.configuration.refresh_from_db()
        self.assertEqual(self.configuration.tooling, "Existing approved tooling")

    def test_gateway_rejects_inactive_stale_and_trusted_guide_mutations(self):
        for change in ("completed", "cancelled", "version", "cycle", "stage"):
            with self.subTest(change=change):
                task = Task.objects.create(title="Work", request="Request", stage=Task.Stage.DEVELOPER)
                run = AgentRun.objects.create(
                    task=task, stage=task.stage, task_version=task.version, status=AgentRun.Status.RUNNING,
                )
                if change == "completed":
                    AgentRun.objects.filter(pk=run.pk).update(status=AgentRun.Status.COMPLETED)
                elif change == "cancelled":
                    AgentRun.objects.filter(pk=run.pk).update(cancel_requested=True)
                else:
                    Task.objects.filter(pk=task.pk).update(**{
                        "version": {"version": 1}, "cycle": {"work_cycle": 1}, "stage": {"stage": Task.Stage.TESTING},
                    }[change])
                status, _ = conversation_request(run.pk, {
                    "method": "POST", "endpoint": "/api/tooling/proposals/", "payload": self.payload,
                })
                self.assertIn(status, (403, 409))
        active = AgentRun.objects.create(stage=AgentRun.PROJECT, task_version=0, status=AgentRun.Status.RUNNING)
        for endpoint in ("/settings/", "/api/tooling/proposals/1/approve/"):
            status, _ = conversation_request(active.pk, {
                "method": "POST", "endpoint": endpoint, "payload": {"action": "approve", "entry": "Bypass"},
            })
            self.assertEqual(status, 403)
        self.assertFalse(ToolingProposal.objects.exists())
