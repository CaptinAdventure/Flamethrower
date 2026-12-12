import json
from asgiref.sync import async_to_sync
from django.test import Client, SimpleTestCase, TransactionTestCase
from django.urls import reverse
from unittest.mock import Mock, patch

from ..agent import RunClient, auto_approve_safe_operation
from ..models import AcpEndpoint, AgentRun, PermissionRequest, RepositorySettings, RunEvent, Task
from ..network_permissions import matching_fetch_domain, reported_fetch_domain


def fetch_call(url="https://agentclientprotocol.com/overview/agents"):
    return {
        "toolCallId": "fetch-id", "kind": "fetch", "title": "Fetch content from this URL.",
        "rawInput": {"url": url},
        "originToolCall": {"kind": "fetch", "rawInput": {"url": url, "max_length": 12000}},
    }


class FetchDomainTests(SimpleTestCase):
    def test_domains_are_normalized_and_match_exact_hosts_only(self):
        for url, domain in (
                ("https://AgentClientProtocol.COM:8443/path?q=test", "agentclientprotocol.com"),
                ("http://agentclientprotocol.com./other", "agentclientprotocol.com"),
                ("https://b\u00fccher.example/path", "xn--bcher-kva.example"),
                ("http://127.0.0.1:8080/", "127.0.0.1"),
                ("http://[::1]:8080/", "::1"),
        ):
            with self.subTest(url=url):
                self.assertEqual(reported_fetch_domain(fetch_call(url)), domain)
                self.assertEqual(matching_fetch_domain(fetch_call(url), [domain]), domain)
        for url in (
                "https://sub.agentclientprotocol.com/",
                "https://agentclientprotocol.com.evil.example/",
                "https://other.example/?url=https://agentclientprotocol.com",
        ):
            self.assertIsNone(matching_fetch_domain(fetch_call(url), ["agentclientprotocol.com"]))

    def test_malformed_urls_and_changed_or_shell_origins_are_not_eligible(self):
        for url in (
                "", "agentclientprotocol.com", "file:///etc/passwd",
                "https://user:password@agentclientprotocol.com/", "https://example.com@evil.example/",
                "https://example.com:invalid/", "https://example.com:99999/", "http://example.com:0/",
                "https://example.com\\@evil.example/", "https://exa mple.com/", "https://example.com/\npath",
                "https://example..com/", "https://-example.com/", "https://[broken/", None,
        ):
            with self.subTest(url=url):
                self.assertIsNone(reported_fetch_domain(fetch_call(url)))
        call = fetch_call()
        for invalid in (
                {**call, "kind": "execute"},
                {**call, "rawInput": {"url": "https://other.example"}},
                {**call, "originToolCall": {}},
                {**call, "originToolCall": {**call["originToolCall"], "kind": "execute"}},
                {**call, "originToolCall": {**call["originToolCall"], "nonReadKind": "execute"}},
        ):
            with self.subTest(invalid=invalid):
                self.assertIsNone(reported_fetch_domain(invalid))


class FetchPermissionTests(TransactionTestCase):
    def setUp(self):
        self.settings, _ = RepositorySettings.objects.get_or_create(pk=1)
        self.endpoint = AcpEndpoint.objects.create(name="Worker", worker_id="network-worker")
        self.task = Task.objects.create(title="Fetch docs", request="Read docs")
        self.run = AgentRun.objects.create(
            task=self.task, acp_endpoint=self.endpoint, status=AgentRun.Status.WAITING,
            task_version=0, request_snapshot="Read docs", plan_snapshot="Fetch docs",
        )
        self.option = {"optionId": "allow-exactly-this", "kind": "allow_once", "name": "Allow once"}
        self.permission = PermissionRequest.objects.create(
            run=self.run, tool_call=fetch_call(),
            options=[self.option, {"optionId": "deny", "kind": "reject_once", "name": "Deny"}],
        )
        self.resolve_url = reverse("resolve_permission", args=[self.permission.pk])

    def test_domain_action_saves_audits_auto_approves_worker_fetches_and_can_be_removed(self):
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(page, "Allow once")
        self.assertContains(page, "Deny")
        self.assertContains(page, "Always allow agentclientprotocol.com")
        self.assertContains(page, "Reported URL:")
        self.assertEqual(self.client.post(self.resolve_url, {
            "option": self.option["optionId"], "fetch_domain": "agentclientprotocol.com",
        }).status_code, 302)
        self.permission.refresh_from_db()
        self.settings.refresh_from_db()
        self.assertTrue(self.permission.resolved)
        self.assertEqual(self.permission.selected_option, self.option["optionId"])
        self.assertEqual(self.settings.allowed_fetch_domains, ["agentclientprotocol.com"])
        decision = json.loads(self.run.events.get(kind="permission decision").content)
        self.assertEqual(decision["origin"], "manual_fetch_allowlist")
        self.assertEqual(decision["allowedFetchDomain"], "agentclientprotocol.com")

        client = RunClient(self.run.pk)
        call = fetch_call("https://agentclientprotocol.com/another-page")
        client.tool_origins["fetch-id"] = call["originToolCall"]
        tool = Mock(tool_call_id="fetch-id")
        tool.model_dump.return_value = {key: value for key, value in call.items() if key != "originToolCall"}
        option = Mock(kind="allow_once")
        option.model_dump.return_value = self.option
        response = async_to_sync(client.request_permission)("session", tool, [option])
        self.assertEqual(response.outcome.option_id, self.option["optionId"])
        automatic = json.loads(self.run.events.filter(kind="permission decision").last().content)
        self.assertTrue(automatic["automatic"])
        self.assertEqual(automatic["origin"], "repository_fetch_policy")
        self.assertEqual(automatic["allowedFetchDomain"], "agentclientprotocol.com")

        remove = reverse("remove_fetch_domain")
        self.assertContains(self.client.get(reverse("permission_settings")), "agentclientprotocol.com")
        self.assertEqual(Client(enforce_csrf_checks=True).post(remove, {
            "domain": "agentclientprotocol.com",
        }).status_code, 403)
        self.assertEqual(self.client.post(remove, {"domain": "agentclientprotocol.com"}).status_code, 302)
        self.assertIsNone(async_to_sync(auto_approve_safe_operation)(
            self.run.pk, call, [self.option], self.option,
        ))
        self.assertEqual(self.client.post(remove, {"domain": "agentclientprotocol.com"}).status_code, 409)

    def test_rules_cannot_be_forged_denied_mixed_or_saved_for_resolved_requests(self):
        for data in (
                {"option": "deny", "fetch_domain": "agentclientprotocol.com"},
                {"option": self.option["optionId"], "fetch_domain": "other.example"},
                {"option": self.option["optionId"], "fetch_domain": ""},
                {"option": self.option["optionId"], "fetch_domain": "agentclientprotocol.com", "mcp_scope": "tool"},
                {"option": "unadvertised", "fetch_domain": "agentclientprotocol.com"},
        ):
            with self.subTest(data=data):
                self.assertEqual(self.client.post(self.resolve_url, data).status_code, 400)
                self.permission.refresh_from_db()
                self.assertFalse(self.permission.resolved)
                self.settings.refresh_from_db()
                self.assertEqual(self.settings.allowed_fetch_domains, [])
        self.assertEqual(Client(enforce_csrf_checks=True).post(self.resolve_url, {
            "option": self.option["optionId"], "fetch_domain": "agentclientprotocol.com",
        }).status_code, 403)
        self.assertEqual(self.client.post(self.resolve_url, {"option": self.option["optionId"]}).status_code, 302)
        self.assertEqual(self.client.post(self.resolve_url, {
            "option": self.option["optionId"], "fetch_domain": "agentclientprotocol.com",
        }).status_code, 409)
        self.settings.refresh_from_db()
        self.assertEqual(self.settings.allowed_fetch_domains, [])

    def test_saving_and_automatic_approval_roll_back_if_auditing_fails(self):
        with patch.object(RunEvent.objects, "create", side_effect=RuntimeError("audit failed")):
            with self.assertRaisesMessage(RuntimeError, "audit failed"):
                self.client.post(self.resolve_url, {
                    "option": self.option["optionId"], "fetch_domain": "agentclientprotocol.com",
                })
        self.permission.refresh_from_db()
        self.settings.refresh_from_db()
        self.assertFalse(self.permission.resolved)
        self.assertEqual(self.settings.allowed_fetch_domains, [])

        self.settings.allowed_fetch_domains = ["agentclientprotocol.com"]
        self.settings.save(update_fields=["allowed_fetch_domains"])
        with patch.object(RunEvent.objects, "create", side_effect=RuntimeError("audit failed")):
            with self.assertRaisesMessage(RuntimeError, "audit failed"):
                async_to_sync(auto_approve_safe_operation)(
                    self.run.pk, fetch_call(), [self.option], self.option,
                )
        self.assertEqual(self.run.permissions.count(), 1)

    def test_saved_domain_does_not_allow_subdomains_commands_or_cancelled_runs(self):
        self.settings.allowed_fetch_domains = ["agentclientprotocol.com"]
        self.settings.allowed_command_prefixes = ["curl"]
        self.settings.save(update_fields=["allowed_fetch_domains", "allowed_command_prefixes"])
        approve = async_to_sync(auto_approve_safe_operation)
        for call in (
                fetch_call("https://sub.agentclientprotocol.com/"),
                fetch_call("https://agentclientprotocol.com.evil.example/"),
                {"kind": "execute", "rawInput": {"command": "curl https://agentclientprotocol.com"}},
                {**fetch_call(), "originToolCall": {"kind": "execute", "rawInput": fetch_call()["rawInput"]}},
        ):
            with self.subTest(call=call):
                self.assertIsNone(approve(self.run.pk, call, [self.option], self.option))
        AgentRun.objects.filter(pk=self.run.pk).update(cancel_requested=True)
        self.assertIsNone(approve(self.run.pk, fetch_call(), [self.option], self.option))
        self.assertEqual(self.run.permissions.count(), 1)

    def test_ineligible_fetch_does_not_offer_or_save_a_domain_rule(self):
        self.permission.tool_call = {
            **fetch_call(), "originToolCall": {"kind": "execute", "rawInput": fetch_call()["rawInput"]},
        }
        self.permission.save(update_fields=["tool_call"])
        self.assertNotContains(self.client.get(reverse("task_detail", args=[self.task.pk])), "Always allow agentclientprotocol.com")
        self.assertEqual(self.client.post(self.resolve_url, {
            "option": self.option["optionId"], "fetch_domain": "agentclientprotocol.com",
        }).status_code, 400)
