from datetime import timedelta
from decimal import Decimal
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from .fake_worker import register_test_presence
from ..acp import AcpUnavailable, create_run, mark_endpoint_checked
from ..agent_scheduler import claim_next_run
from ..forms import AcpEndpointForm
from ..models import ACPUsageSnapshot, AcpEndpoint, AgentRun, RepositorySettings, Task, WorkerPresence


class AcpEndpointTests(TestCase):
    def setUp(self):
        self.first = AcpEndpoint.objects.create(name="First", worker_id="test-64001", priority=1, session_limit=1)
        self.second = AcpEndpoint.objects.create(name="Second", worker_id="test-64002", priority=2, session_limit=1)
        register_test_presence(self.first)
        register_test_presence(self.second)
        discovery = patch("flamethrower.rabbit_presence.discovery_available", return_value=True)
        discovery.start()
        self.addCleanup(discovery.stop)

    def test_acp_list_route_remains_available(self):
        response = self.client.get(reverse("acp_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "First")
        self.assertContains(response, "Second")
        self.assertContains(response, "Discovered ACPs")
        self.assertContains(response, "Configured ACPs")
        self.assertContains(response, reverse("acp_detail", args=[self.first.pk]))
        self.assertNotContains(response, "Saved fetch-domain approval rules")
        self.assertNotContains(response, "Month-to-date reported usage")

    def test_permission_settings_has_all_permission_blocks_and_returns_after_changes(self):
        response = self.client.get(reverse("permission_settings"))
        for heading in ("Experimental assisted permissions", "Saved fetch-domain approval rules",
                        "Saved repository read/search permissions", "Saved MCP tool approval rules",
                        "Saved command-prefix approval rules"):
            self.assertContains(response, heading)
        self.assertNotContains(response, "Configured ACPs")
        response = self.client.post(reverse("set_safe_operations"), {"allow_safe_operations": "true"})
        self.assertRedirects(response, reverse("permission_settings"))
        response = self.client.post(reverse("set_safe_read_paths"), {"safe_read_paths": "relative/path"})
        self.assertEqual(response.status_code, 400)
        self.assertTemplateUsed(response, "tasks/permission_settings.html")
        self.assertTrue(response.context["safe_read_paths_form"].errors)

    def test_removing_permission_rules_returns_to_permission_settings(self):
        RepositorySettings.objects.filter(pk=1).update(
            allowed_fetch_domains=["example.com"],
            allowed_command_prefixes=["git status"],
            allowed_mcp_tools=[{"server": "flamethrower", "tool": None}],
        )
        for action, data in (
                ("remove_fetch_domain", {"domain": "example.com"}),
                ("remove_command_prefix", {"prefix": "git status"}),
                ("remove_mcp_rule", {"scope": "server", "server": "flamethrower"}),
        ):
            with self.subTest(action=action):
                self.assertRedirects(self.client.post(reverse(action), data), reverse("permission_settings"))

    def test_fetch_domains_table_removes_only_the_selected_rule(self):
        RepositorySettings.objects.filter(pk=1).update(allowed_fetch_domains=["example.com", "other.org"])
        url = reverse("permission_settings")
        page = self.client.get(url)
        self.assertContains(page, 'aria-label="Saved fetch-domain approval rules"')
        self.assertContains(page, '<th scope="col">Domain</th>', html=True)
        for domain in ("example.com", "other.org"):
            self.assertContains(page, f'<code>{domain}</code>', html=True)
            self.assertContains(page, f'name="domain" value="{domain}" class="secondary" aria-label="Remove {domain}"')
        self.assertRedirects(self.client.post(reverse("remove_fetch_domain"), {"domain": "example.com"}), url)
        self.assertEqual(RepositorySettings.objects.get(pk=1).allowed_fetch_domains, ["other.org"])
        self.client.post(reverse("remove_fetch_domain"), {"domain": "other.org"})
        self.assertContains(self.client.get(url), "No fetch domains allowed.")

    def test_mcp_rules_table_preserves_exact_rule_details(self):
        plain = {"server": "flamethrower", "tool": "get_task"}
        mismatch = {**plain, "kindMismatch": {"origin": "read", "permission": "read", "intermediate": "execute"}}
        server = {"server": "flamethrower", "tool": None}
        RepositorySettings.objects.filter(pk=1).update(allowed_mcp_tools=[plain, mismatch, server])
        url = reverse("permission_settings")
        page = self.client.get(url)
        self.assertContains(page, 'aria-label="Saved MCP tool approval rules"')
        self.assertContains(page, '<th scope="col">Tool</th>', html=True)
        self.assertContains(page, "All tools")
        self.assertContains(page, "<td>Original kind: read · Permission kind: read · Update kind: execute</td>", html=True)
        self.assertContains(page, 'name="scope" value="server"')
        self.assertContains(page, 'name="scope" value="tool"', count=2)
        self.assertContains(page, 'name="kind_mismatch" value="read:read"')
        self.assertContains(page, 'name="intermediate_kind" value="execute"')
        self.assertRedirects(self.client.post(reverse("remove_mcp_rule"), {
            "server": "flamethrower", "scope": "tool", "tool": "get_task",
            "kind_mismatch": "read:read", "intermediate_kind": "execute",
        }), url)
        self.assertEqual(RepositorySettings.objects.get(pk=1).allowed_mcp_tools, [plain, server])
        RepositorySettings.objects.filter(pk=1).update(allowed_mcp_tools=[])
        self.assertContains(self.client.get(url), "No MCP tools allowed.")

    def test_command_prefix_tables_keep_worker_and_local_rules_separate(self):
        RepositorySettings.objects.filter(pk=1).update(
            allowed_command_prefixes=["git status"], worker_allowed_command_prefixes=["git status"],
        )
        url = reverse("permission_settings")
        page = self.client.get(url)
        self.assertContains(page, 'aria-label="Worker command-prefix rules"')
        self.assertContains(page, 'aria-label="Local command-prefix rules"')
        self.assertContains(page, '<th scope="col">Command prefix</th>', count=2, html=True)
        self.assertContains(page, 'name="scope" value="worker"', count=1)
        self.assertContains(page, 'aria-label="Remove worker rule git status"')
        self.assertContains(page, 'aria-label="Remove local rule git status"')
        self.assertRedirects(self.client.post(reverse("remove_command_prefix"), {
            "prefix": "git status", "scope": "worker",
        }), url)
        settings = RepositorySettings.objects.get(pk=1)
        self.assertEqual(settings.worker_allowed_command_prefixes, [])
        self.assertEqual(settings.allowed_command_prefixes, ["git status"])
        self.assertContains(self.client.get(url), "No worker command prefixes allowed.")
        self.client.post(reverse("remove_command_prefix"), {"prefix": "git status"})
        self.assertContains(self.client.get(url), "No command prefixes allowed.")

    def test_acp_detail_shows_worker_capacity_and_runs(self):
        WorkerPresence.objects.filter(worker_id=self.first.worker_id).update(
            os="Linux", hostname="worker-host", project_folder="/srv/project", session_limit=3,
        )
        task = self.task()
        run = AgentRun.objects.create(
            task=task, acp_endpoint=self.first, stage=Task.Stage.DEVELOPER, task_version=task.version,
            request_snapshot="r", plan_snapshot="p", status=AgentRun.Status.RUNNING,
        )
        project = AgentRun.objects.create(
            acp_endpoint=self.first, stage=AgentRun.PROJECT, task_version=0,
            request_snapshot="r", plan_snapshot="", status=AgentRun.Status.INTERRUPTED,
        )
        other = AgentRun.objects.create(
            task=self.task(), acp_endpoint=self.second, task_version=0,
            request_snapshot="r", plan_snapshot="", status=AgentRun.Status.COMPLETED,
        )
        url = reverse("acp_detail", args=[self.first.pk])
        response = self.client.get(url)
        self.assertContains(response, "worker-host")
        self.assertContains(response, "/srv/project")
        self.assertContains(response, "<p><strong>Sessions:</strong> 2 reserved / 1 effective · 1 configured · 3 worker limit</p>", html=True)
        self.assertContains(response, "3 worker limit")
        self.assertContains(response, reverse("run_activity", args=[task.pk, run.pk]))
        self.assertContains(response, reverse("project_run_detail", args=[project.pk]))
        self.assertNotContains(response, reverse("run_activity", args=[other.task_id, other.pk]))
        self.assertNotContains(response, "Check connection")
        self.assertContains(self.client.get(reverse("acp_list")), f'href="{url}"')
        self.assertContains(self.client.get(reverse("run_activity", args=[task.pk, run.pk])), f'href="{url}"')

    def test_acp_detail_shows_known_models_and_distinguishes_empty_catalogs(self):
        url = reverse("acp_detail", args=[self.first.pk])
        self.assertContains(self.client.get(url), "No models discovered yet.")
        AcpEndpoint.objects.filter(pk=self.first.pk).update(
            available_models=[{"id": "provider:model", "name": "Model <preview>"}],
            models_checked_at=timezone.now(),
        )
        AcpEndpoint.objects.filter(pk=self.second.pk).update(
            available_models=[{"id": "other:model", "name": "Other worker model"}],
        )
        page = self.client.get(url)
        self.assertContains(page, 'aria-label="Known models"')
        self.assertContains(page, "Model &lt;preview&gt;")
        self.assertContains(page, "<code>provider:model</code>", html=True)
        self.assertNotContains(page, "Other worker model")
        AcpEndpoint.objects.filter(pk=self.first.pk).update(available_models=[])
        self.assertContains(self.client.get(url), "did not advertise selectable models at the last refresh")

    def test_acp_detail_missing_presence_and_paginated_history(self):
        WorkerPresence.objects.filter(worker_id=self.first.worker_id).delete()
        task = self.task()
        AgentRun.objects.bulk_create([
            AgentRun(task=task, acp_endpoint=self.first, task_version=0,
                     request_snapshot="r", plan_snapshot="", status=AgentRun.Status.COMPLETED)
            for _ in range(26)
        ])
        url = reverse("acp_detail", args=[self.first.pk])
        response = self.client.get(url)
        self.assertContains(response, "Not seen")
        self.assertContains(response, "worker limit unknown")
        self.assertContains(response, "Worker offline or presence stale")
        self.assertContains(response, 'href="?page=2"')
        self.assertEqual(len(response.context["recent_runs"]), 25)
        response = self.client.get(url, {"page": 2})
        self.assertEqual(len(response.context["recent_runs"]), 1)
        self.assertContains(response, 'href="?page=1"')
        with patch("flamethrower.rabbit_presence.discovery_available", return_value=False):
            self.assertContains(self.client.get(url), "Discovery unavailable")
        self.assertEqual(self.client.get(reverse("acp_detail", args=[999999])).status_code, 404)
        self.assertEqual(self.client.post(url).status_code, 405)

    def test_explicit_approval_enables_discovered_worker_for_run_selection(self):
        import uuid

        AcpEndpoint.objects.update(enabled=False)
        presence = WorkerPresence.objects.create(
            worker_id="new-worker", instance_id=uuid.uuid4(), version=3, session_limit=5, last_seen=timezone.now(),
        )
        with self.assertRaises(AcpUnavailable):
            self.create_run_for_task(self.run_task())
        with patch("tasks.views.acps.check_endpoint_connection"):
            response = self.client.post(reverse("acp_add_discovered", args=[presence.pk]), follow=True)
        endpoint = AcpEndpoint.objects.get(worker_id="new-worker")
        self.assertTrue(endpoint.enabled)
        self.assertContains(response, "Worker approved and enabled.")
        run = self.create_run_for_task(self.run_task())
        claimed = claim_next_run()
        self.assertEqual((claimed.pk, claimed.acp_endpoint_id), (run.pk, endpoint.pk))

    def test_acp_usage_summary_groups_currencies_and_limits_period_by_run_creation(self):
        task = self.task()
        runs = []
        for endpoint, label in (
                (self.first, "USD run"), (self.first, "EUR run"),
                (self.first, "Unreported run"), (self.first, "Old run"),
        ):
            runs.append(AgentRun.objects.create(
                task=task, acp_endpoint=endpoint, task_version=task.version,
                request_snapshot=label, plan_snapshot="Plan", status=AgentRun.Status.COMPLETED,
            ))
        now = timezone.now()
        month_start = timezone.localtime(now).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        AgentRun.objects.filter(pk__in=[run.pk for run in runs[:3]]).update(created_at=now)
        AgentRun.objects.filter(pk=runs[3].pk).update(created_at=month_start - timedelta(seconds=1))
        ACPUsageSnapshot.objects.create(
            run=runs[0], cost_amount=Decimal("0.25"), cost_currency="USD",
            total_tokens=100, input_tokens=80, output_tokens=20,
        )
        ACPUsageSnapshot.objects.create(
            run=runs[1], cost_amount=Decimal("0.40"), cost_currency="EUR",
            total_tokens=50, input_tokens=35, output_tokens=15,
        )
        ACPUsageSnapshot.objects.create(
            run=runs[3], cost_amount=Decimal("99.00"), cost_currency="USD",
        )

        response = self.client.get(reverse("credit_reporting"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "0.25 USD")
        self.assertContains(response, "0.4 EUR")
        self.assertNotContains(response, "99.00 USD")
        self.assertContains(response, "150 total")
        self.assertContains(response, f'href="{reverse("run_activity", args=[task.pk, runs[0].pk])}"')
        self.assertContains(response, f'href="{reverse("run_activity", args=[task.pk, runs[2].pk])}"')
        self.assertEqual(len(response.context["rows"][0]["usage"]["runs_without_cost"]), 1)

    def task(self, **values):
        return Task.objects.create(title="Task", request="Request", **values)

    def create_run_for_task(self, task, **values):
        return create_run(
            task, stage=Task.Stage.DEVELOPER, task_version=task.version, work_cycle=task.work_cycle,
            request_snapshot="Request", plan_snapshot="Plan", **values,
        )

    def run_task(self, **values):
        return self.task(stage=Task.Stage.DEVELOPER, approval_state=Task.ApprovalState.PLAN_APPROVED, **values)

    def test_auto_selection_queues_and_claims_by_priority_and_capacity(self):
        self.first.priority = 2
        self.first.session_limit = 1
        self.first.save(update_fields=["priority", "session_limit"])
        self.second.priority = 1
        self.second.session_limit = 1
        self.second.save(update_fields=["priority", "session_limit"])

        first_run = self.create_run_for_task(self.run_task())
        second_run = self.create_run_for_task(self.run_task())
        waiting = self.create_run_for_task(self.run_task())
        for run in (first_run, second_run, waiting):
            self.assertEqual(run.status, AgentRun.Status.PENDING)
            self.assertIsNone(run.acp_endpoint)
        first_claim = claim_next_run()
        second_claim = claim_next_run()
        self.assertEqual((first_claim.pk, first_claim.acp_endpoint_id), (first_run.pk, self.second.pk))
        self.assertEqual((second_claim.pk, second_claim.acp_endpoint_id), (second_run.pk, self.first.pk))
        self.assertIsNone(claim_next_run())
        first_claim.status = AgentRun.Status.INTERRUPTED
        first_claim.save(update_fields=["status"])
        self.assertIsNone(claim_next_run())
        first_claim.status = AgentRun.Status.ACKNOWLEDGED
        first_claim.save(update_fields=["status"])
        claimed = claim_next_run()
        self.assertEqual((claimed.pk, claimed.acp_endpoint_id), (waiting.pk, self.second.pk))

    def test_explicit_selection_queues_without_fallback_and_rejects_disabled(self):
        self.first.session_limit = 1
        self.first.save(update_fields=["session_limit"])
        task = self.run_task(
            selected_acp_endpoint=self.first,
        )
        first = self.create_run_for_task(task)
        waiting = self.create_run_for_task(self.run_task(
            selected_acp_endpoint=self.first,
        ))
        automatic = self.create_run_for_task(self.run_task())
        self.assertEqual((first.status, waiting.status), (AgentRun.Status.PENDING, AgentRun.Status.PENDING))
        self.assertEqual(waiting.acp_endpoint_id, self.first.pk)
        self.assertEqual(claim_next_run().pk, first.pk)
        claimed = claim_next_run()
        self.assertEqual((claimed.pk, claimed.acp_endpoint_id), (automatic.pk, self.second.pk))
        self.assertIsNone(claim_next_run())
        first.refresh_from_db()
        first.status = AgentRun.Status.COMPLETED
        first.save(update_fields=["status"])
        self.assertEqual(claim_next_run().pk, waiting.pk)

        self.first.enabled = False
        self.first.save(update_fields=["enabled"])
        with self.assertRaisesMessage(AcpUnavailable, "selected ACP is disabled"):
            self.create_run_for_task(self.run_task(
                selected_acp_endpoint=self.first,
            ))

    def test_explicit_selection_waits_for_connection_check_after_known_failure(self):
        self.first.last_error = "Connection refused"
        self.first.save(update_fields=["last_error"])
        task = self.run_task(
            selected_acp_endpoint=self.first,
        )
        run = self.create_run_for_task(task)
        self.assertEqual(run.status, AgentRun.Status.PENDING)
        self.assertEqual(run.acp_endpoint_id, self.first.pk)
        self.assertIsNone(claim_next_run())

        with patch(
                "tasks.views.acps.check_endpoint_connection",
                side_effect=lambda endpoint: mark_endpoint_checked(endpoint.pk),
        ) as check:
            response = self.client.post(reverse("acp_check", args=[self.first.pk]))
        self.assertEqual(response.status_code, 302)
        check.assert_called_once()
        self.first.refresh_from_db()
        self.assertEqual(self.first.last_error, "")
        self.assertIsNotNone(self.first.last_success_at)
        claimed = claim_next_run()
        self.assertEqual((claimed.pk, claimed.acp_endpoint_id), (run.pk, self.first.pk))

    def test_distinct_endpoints_can_run_concurrently(self):
        first_task = self.run_task()
        first_run = self.create_run_for_task(first_task)
        second_task = self.run_task(selected_acp_endpoint=self.second)
        second_run = self.create_run_for_task(second_task)
        self.assertIsNone(first_run.acp_endpoint_id)
        self.assertEqual(second_run.acp_endpoint_id, self.second.pk)
        first_claim, second_claim = claim_next_run(), claim_next_run()
        self.assertEqual((first_claim.pk, first_claim.acp_endpoint_id), (first_run.pk, self.first.pk))
        self.assertEqual((second_claim.pk, second_claim.acp_endpoint_id), (second_run.pk, self.second.pk))

    def test_endpoint_form_requires_a_unique_worker_id(self):
        for values in (
                {"name": "Missing worker", "worker_id": "", "priority": 1, "session_limit": 1, "enabled": True},
                {"name": "Duplicate worker", "worker_id": self.first.worker_id, "priority": 1, "session_limit": 1, "enabled": True},
        ):
            with self.subTest(values=values):
                self.assertFalse(AcpEndpointForm(values).is_valid())

    def test_task_selection_is_persisted_without_invalidating_approval(self):
        task = self.task(stage=Task.Stage.DEVELOPER, approval_state=Task.ApprovalState.PLAN_APPROVED)
        response = self.client.post(reverse("task_edit", args=[task.pk]), {
            "version": task.version, "stage_version": task.stage_version,
            "title": task.title, "request": task.request, "plan": task.plan,
            "acp_selection": Task.AcpSelection.EXPLICIT,
            "selected_acp_endpoint": self.second.pk,
        })
        self.assertEqual(response.status_code, 302)
        task.refresh_from_db()
        self.assertEqual(task.acp_selection, Task.AcpSelection.EXPLICIT)
        self.assertEqual(task.selected_acp_endpoint, self.second)
        self.assertEqual(task.approval_state, Task.ApprovalState.PLAN_APPROVED)
        self.assertEqual(task.version, 0)

    def test_reserved_endpoint_cannot_be_deleted(self):
        task = self.run_task()
        self.create_run_for_task(task)
        self.assertEqual(claim_next_run().acp_endpoint_id, self.first.pk)
        self.first.enabled = False
        self.first.save(update_fields=["enabled"])
        self.assertEqual(
            self.client.post(reverse("acp_delete", args=[self.first.pk])).status_code,
            409,
        )

    def test_repository_safe_read_setting_defaults_off_and_can_be_toggled_with_csrf(self):
        repository_settings = RepositorySettings.objects.get(pk=1)
        self.assertFalse(repository_settings.allow_safe_operations)
        url = reverse("set_safe_operations")
        csrf_client = Client(enforce_csrf_checks=True)
        self.assertEqual(csrf_client.post(url, {"allow_safe_operations": "true"}).status_code, 403)
        self.assertEqual(self.client.post(url, {"allow_safe_operations": "invalid"}).status_code, 400)
        self.assertEqual(self.client.post(url, {"allow_safe_operations": "true"}).status_code, 302)
        repository_settings.refresh_from_db()
        self.assertTrue(repository_settings.allow_safe_operations)
        self.assertEqual(self.client.post(url, {"allow_safe_operations": "false"}).status_code, 302)
        repository_settings.refresh_from_db()
        self.assertFalse(repository_settings.allow_safe_operations)

    def test_read_allowlist_saves_resolved_files_and_directories_without_enabling_policy(self):
        url = reverse("set_safe_read_paths")
        remove_url = reverse("remove_safe_read_path")
        with TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory).resolve()
            executable = directory / "python"
            executable.write_text("test")
            alias = directory / "python-link"
            alias.symlink_to(executable)
            self.assertEqual(Client(enforce_csrf_checks=True).post(url, {"safe_read_paths": str(directory)}).status_code, 403)
            self.assertEqual(Client(enforce_csrf_checks=True).post(remove_url, {"path": str(directory), "kind": "directory"}).status_code, 403)
            self.assertEqual(self.client.get(url).status_code, 405)
            self.assertEqual(self.client.get(remove_url).status_code, 405)
            self.assertRedirects(self.client.post(url, {"safe_read_paths": str(directory)}), reverse("permission_settings"))
            self.assertRedirects(self.client.post(url, {"safe_read_paths": str(alias)}), reverse("permission_settings"))
            settings = RepositorySettings.objects.get(pk=1)
            entries = [
                {"path": str(directory), "kind": "directory"},
                {"path": str(executable), "kind": "file"},
            ]
            self.assertEqual(settings.safe_read_paths, entries)
            self.assertFalse(settings.allow_safe_operations)
            page = self.client.get(reverse("permission_settings"))
            self.assertContains(page, 'aria-label="Additional allowed paths"')
            self.assertContains(page, str(directory))
            self.assertContains(page, str(executable))
            self.assertContains(page, 'form="add-safe-read-path"')
            duplicate = self.client.post(url, {"safe_read_paths": str(executable)})
            self.assertEqual(duplicate.status_code, 400)
            self.assertContains(duplicate, "already saved", status_code=400)
            self.assertEqual(RepositorySettings.objects.get(pk=1).safe_read_paths, entries)
            executable.unlink()
            self.assertRedirects(self.client.post(remove_url, entries[1]), reverse("permission_settings"))
            self.assertEqual(RepositorySettings.objects.get(pk=1).safe_read_paths, entries[:1])
            self.assertEqual(self.client.post(remove_url, entries[1]).status_code, 409)
            self.assertRedirects(self.client.post(remove_url, entries[0]), reverse("permission_settings"))
            self.assertContains(self.client.get(reverse("permission_settings")), "No additional paths allowed.")

    def test_read_allowlist_rejects_invalid_paths_without_replacing_saved_policy(self):
        url = reverse("set_safe_read_paths")
        with TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory).resolve()
            saved = [{"path": str(directory), "kind": "directory"}]
            RepositorySettings.objects.filter(pk=1).update(safe_read_paths=saved)
            broken_link = directory / "broken"
            broken_link.symlink_to(directory / "missing")
            for value in ("", "relative/path", str(directory / "missing"), str(broken_link)):
                with self.subTest(value=value):
                    page = self.client.post(url, {"safe_read_paths": value})
                    self.assertEqual(page.status_code, 400)
                    self.assertTrue(page.context["safe_read_paths_form"].errors)
                    self.assertEqual(RepositorySettings.objects.get(pk=1).safe_read_paths, saved)

    def test_remove_command_prefix_requires_csrf_and_preserves_other_rules(self):
        RepositorySettings.objects.filter(pk=1).update(
            allowed_command_prefixes=["python manage.py test", "git status"],
            worker_allowed_command_prefixes=["git status"],
        )
        url = reverse("remove_command_prefix")
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(Client(enforce_csrf_checks=True).post(url, {"prefix": "git status"}).status_code, 403)
        self.assertEqual(self.client.post(url, {"prefix": "missing"}).status_code, 409)
        self.assertEqual(self.client.post(url, {"prefix": "git status"}).status_code, 302)
        self.assertEqual(RepositorySettings.objects.get(pk=1).allowed_command_prefixes, ["python manage.py test"])
        self.assertEqual(RepositorySettings.objects.get(pk=1).worker_allowed_command_prefixes, ["git status"])
        self.assertEqual(self.client.post(url, {"prefix": "git status", "scope": "worker"}).status_code, 302)
        self.assertEqual(RepositorySettings.objects.get(pk=1).worker_allowed_command_prefixes, [])

    def test_csrf_is_required_for_endpoint_mutations(self):
        client = Client(enforce_csrf_checks=True)
        response = client.post(reverse("acp_create"), {
            "name": "CSRF check", "worker_id": "test-csrf",
            "priority": 3, "enabled": "on",
        })
        self.assertEqual(response.status_code, 403)
