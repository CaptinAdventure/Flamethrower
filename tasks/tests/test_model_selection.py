import asyncio
from acp import PROTOCOL_VERSION
from acp.schema import InitializeResponse, NewSessionResponse, SetSessionConfigOptionResponse
from asgiref.sync import async_to_sync
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from unittest.mock import AsyncMock, Mock, patch

from .fake_worker import register_test_presence
from ..acp import check_endpoint_connection, create_project_run, create_run
from ..agent import requeue_before_start
from ..agent_scheduler import claim_next_run
from ..model_selection import configure_run_model, session_models
from ..models import AcpEndpoint, AgentRun, Task


def model_option(current="default", *, grouped=False):
    models = [
        {"value": "default", "name": "Worker default"},
        {"value": "chosen:model", "name": "Chosen model"},
    ]
    return {
        "id": "provider-model", "type": "select", "name": "Model", "category": "model",
        "currentValue": current,
        "options": [{"group": "provider", "name": "Provider", "options": models}] if grouped else models,
    }


class TaskModelSelectionTests(TestCase):
    def setUp(self):
        self.first = AcpEndpoint.objects.create(
            name="First", worker_id="model-worker-1", priority=1,
            available_models=[{"id": "same", "name": "First model"}],
        )
        self.second = AcpEndpoint.objects.create(
            name="Second", worker_id="model-worker-2", priority=2,
            available_models=[{"id": "same", "name": "Second model"}],
        )
        register_test_presence(self.first)
        register_test_presence(self.second)
        self.enterContext(patch("flamethrower.rabbit_presence.discovery_available", return_value=True))
        self.task = Task.objects.create(
            title="Work", request="r", plan="p", approval_state=Task.ApprovalState.PLAN_APPROVED, stage=Task.Stage.DEVELOPER,
        )
        self.url = reverse("set_task_model", args=[self.task.pk])

    def save_model(self, value):
        self.task.refresh_from_db()
        return self.client.post(self.url, {
            "model": value, "version": self.task.version, "stage_version": self.task.stage_version,
        })

    def new_run(self):
        self.task.refresh_from_db()
        return create_run(
            self.task, stage=self.task.stage, task_version=self.task.version, work_cycle=self.task.work_cycle,
            request_snapshot=self.task.request, plan_snapshot=self.task.plan,
        )

    def test_acp_edit_saves_stage_defaults_and_automatic(self):
        url = reverse("acp_edit", args=[self.first.pk])
        page = self.client.get(url)
        for field in ("architect", "breakdown", "developer", "testing", "review", "project"):
            self.assertContains(page, f'name="model_{field}"')
            self.assertEqual(page.context["form"].fields[f"model_{field}"].choices[0], ("", "Automatic"))
        data = {
            "name": self.first.name, "worker_id": self.first.worker_id, "priority": 1,
            "session_limit": 5, "enabled": "on", "model_developer": "same", "model_project": "same",
        }
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.first.refresh_from_db()
        self.assertEqual(self.first.default_models, {"developer": "same", "project": "same"})
        page = self.client.get(url)
        self.assertEqual(page.context["form"]["model_developer"].value(), "same")
        self.assertEqual(self.client.post(url, {**data, "model_developer": "invalid"}).status_code, 200)
        self.first.refresh_from_db()
        self.assertEqual(self.first.default_models["developer"], "same")
        self.assertEqual(self.client.post(url, {**data, "model_developer": ""}).status_code, 302)
        self.first.refresh_from_db()
        self.assertEqual(self.first.default_models, {"project": "same"})

    def test_missing_catalog_retains_saved_model_and_worker_change_clears_defaults(self):
        AcpEndpoint.objects.filter(pk=self.first.pk).update(default_models={"developer": "old"}, available_models=[])
        url = reverse("acp_edit", args=[self.first.pk])
        self.assertContains(self.client.get(url), "old (not currently advertised)")
        data = {"name": self.first.name, "worker_id": "replacement", "priority": 1,
                "session_limit": 5, "enabled": "on", "model_developer": "old"}
        self.assertContains(self.client.post(url, data), "Select Automatic before changing the worker ID.")
        data["model_developer"] = ""
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.first.refresh_from_db()
        self.assertEqual(self.first.default_models, {})

    def test_automatic_snapshots_defaults_and_explicit_model_overrides_them(self):
        AcpEndpoint.objects.filter(pk=self.first.pk).update(default_models={"developer": "first-old"})
        run = self.new_run()
        AcpEndpoint.objects.filter(pk=self.first.pk).update(default_models={"developer": "first-new"})
        claimed = claim_next_run()
        self.assertEqual((claimed.pk, claimed.acp_endpoint_id, claimed.model_id), (run.pk, self.first.pk, "first-old"))
        AgentRun.objects.filter(pk=run.pk).update(status=AgentRun.Status.COMPLETED)
        self.save_model(f"{self.first.pk}:same")
        explicit = self.new_run()
        self.assertEqual((explicit.model_id, explicit.default_models_snapshot), ("same", None))
        self.assertEqual(claim_next_run().model_id, "same")

    def test_automatic_routes_retry_to_other_worker_with_its_own_snapshot(self):
        AcpEndpoint.objects.filter(pk=self.first.pk).update(default_models={"developer": "one"})
        AcpEndpoint.objects.filter(pk=self.second.pk).update(default_models={"developer": "two"})
        run = self.new_run()
        self.assertEqual(claim_next_run().model_id, "one")
        requeue_before_start(run.pk, "Worker is full")
        run.refresh_from_db()
        self.assertEqual((run.acp_endpoint_id, run.model_id), (None, ""))
        AcpEndpoint.objects.filter(pk=self.first.pk).update(enabled=False)
        AgentRun.objects.filter(pk=run.pk).update(dispatch_after=None)
        claimed = claim_next_run()
        self.assertEqual((claimed.acp_endpoint_id, claimed.model_id), (self.second.pk, "two"))

    def test_project_inquiry_defaults_do_not_apply_to_project_planning(self):
        AcpEndpoint.objects.filter(pk=self.first.pk).update(default_models={"project": "inquiry"})
        inquiry = create_project_run("Question", self.first)
        self.assertEqual(claim_next_run().model_id, "inquiry")
        AgentRun.objects.filter(pk=inquiry.pk).update(status=AgentRun.Status.COMPLETED)
        planning = create_project_run("Plan", self.first, mode=AgentRun.ProjectMode.PLANNING)
        self.assertEqual(claim_next_run().model_id, "")
        self.assertIsNone(planning.default_models_snapshot)

    def test_each_stage_uses_its_default_and_missing_default_is_automatic(self):
        defaults = {"architect": "a", "breakdown": "b", "developer": "d", "testing": "t", "review": "r"}
        AcpEndpoint.objects.filter(pk=self.first.pk).update(default_models=defaults)
        for stage, expected in defaults.items():
            with self.subTest(stage=stage):
                task = Task.objects.create(title=stage, request="r", stage=stage)
                run = create_run(task, stage=stage, task_version=task.version, request_snapshot="r", plan_snapshot="")
                self.assertEqual(claim_next_run().model_id, expected)
                AgentRun.objects.filter(pk=run.pk).update(status=AgentRun.Status.COMPLETED)
        AcpEndpoint.objects.filter(pk=self.first.pk).update(default_models={})
        self.assertEqual(self.new_run().model_id, "")
        self.assertEqual(claim_next_run().model_id, "")

    def test_ai_tab_has_automatic_first_and_model_choices_grouped_by_worker(self):
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(page, 'data-task-tab="ai-settings"')
        self.assertContains(page, "<h2>Model</h2>", html=True)
        self.assertContains(page, '<option value="" selected>Automatic</option>', html=True)
        choices = page.context["ai_model_form"].fields["model"].choices
        self.assertEqual(choices[0], ("", "Automatic"))
        self.assertEqual(choices[1][0], "First (model-worker-1)")
        self.assertEqual(choices[2][0], "Second (model-worker-2)")

    def test_saving_during_run_preserves_workflow_and_run_snapshot(self):
        run = self.new_run()
        AgentRun.objects.filter(pk=run.pk).update(status=AgentRun.Status.RUNNING)
        with patch("tasks.agent_scheduler.wake_scheduler") as wake:
            response = self.save_model(f"{self.second.pk}:same")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("task_detail", args=[self.task.pk]) + "#ai-settings")
        self.task.refresh_from_db()
        self.assertEqual((self.task.model_endpoint_id, self.task.model_id), (self.second.pk, "same"))
        self.assertEqual((self.task.stage, self.task.approval_state, self.task.version, self.task.work_cycle),
                         (Task.Stage.DEVELOPER, Task.ApprovalState.PLAN_APPROVED, 0, 0))
        run.refresh_from_db()
        self.assertEqual((run.status, run.model_id, run.acp_endpoint_id), (AgentRun.Status.RUNNING, "", None))
        self.assertEqual(self.task.runs.count(), 1)
        self.assertFalse(self.task.approvals.exists())
        wake.assert_not_called()
        self.assertContains(Client().get(reverse("task_detail", args=[self.task.pk])),
                            f'<option value="{self.second.pk}:same" selected>Second model</option>', html=True)

    def test_specific_model_routes_to_its_worker_and_automatic_restores_existing_routing(self):
        Task.objects.filter(pk=self.task.pk).update(
            selected_acp_endpoint=self.first,
        )
        self.assertEqual(self.save_model(f"{self.second.pk}:same").status_code, 302)
        run = self.new_run()
        self.assertEqual((run.acp_endpoint_id, run.model_id), (self.second.pk, "same"))
        claimed = claim_next_run()
        self.assertEqual(claimed.acp_endpoint_id, self.second.pk)
        self.assertEqual(self.save_model("").status_code, 302)
        run.refresh_from_db()
        self.assertEqual((run.acp_endpoint_id, run.model_id), (self.second.pk, "same"))
        AgentRun.objects.filter(pk=run.pk).update(status=AgentRun.Status.COMPLETED)
        restored = self.new_run()
        self.assertEqual((restored.acp_endpoint_id, restored.model_id), (self.first.pk, ""))

    def test_automatic_keeps_priority_routing_and_requeue_preserves_pinned_worker(self):
        automatic = self.new_run()
        self.assertEqual((automatic.acp_endpoint_id, automatic.model_id), (None, ""))
        self.assertEqual(claim_next_run().acp_endpoint_id, self.first.pk)
        AgentRun.objects.filter(pk=automatic.pk).update(status=AgentRun.Status.COMPLETED)
        self.save_model(f"{self.second.pk}:same")
        selected = self.new_run()
        claim_next_run()
        self.save_model("")
        requeue_before_start(selected.pk, "Worker briefly unavailable")
        selected.refresh_from_db()
        self.assertEqual((selected.status, selected.acp_endpoint_id), (AgentRun.Status.PENDING, self.second.pk))

    def test_invalid_stale_and_csrf_requests_cannot_change_the_selection(self):
        data = {"model": f"{self.first.pk}:same", "version": 0, "stage_version": 0}
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(Client(enforce_csrf_checks=True).post(self.url, data).status_code, 403)
        self.assertEqual(self.save_model("999:unadvertised").status_code, 400)
        self.assertEqual(self.save_model(f"{self.first.pk}:same").status_code, 302)
        self.assertEqual(self.client.post(self.url, {**data, "model": ""}).status_code, 409)
        self.task.refresh_from_db()
        self.assertEqual(self.task.model_id, "same")

    def test_refresh_skips_busy_workers_and_reports_success_and_unsupported_models(self):
        AgentRun.objects.create(task=self.task, acp_endpoint=self.first, task_version=0, status=AgentRun.Status.RUNNING)
        with patch("tasks.acp.check_endpoint_connection") as probe:
            response = self.client.post(reverse("refresh_task_models", args=[self.task.pk]), follow=True)
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(probe.call_args.args[0].pk, self.second.pk)
        self.assertContains(response, "Finish active runs")
        self.assertContains(response, "Refreshed 1 model choices")
        AcpEndpoint.objects.filter(pk=self.second.pk).update(available_models=[])
        with patch("tasks.acp.check_endpoint_connection"):
            response = self.client.post(reverse("refresh_task_models", args=[self.task.pk]), follow=True)
        self.assertContains(response, "does not advertise selectable models")

    def test_disabled_or_unadvertised_saved_choice_remains_visible_and_can_be_cleared(self):
        self.save_model(f"{self.second.pk}:same")
        AcpEndpoint.objects.filter(pk=self.second.pk).update(enabled=False, available_models=[])
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertContains(page, "Current selection (not currently advertised)")
        self.assertEqual(self.save_model("").status_code, 302)
        self.task.refresh_from_db()
        self.assertIsNone(self.task.model_endpoint_id)

    def test_parent_requires_propagation_choice_before_saving_any_preferences(self):
        child = Task.objects.create(title="Child", request="r", parent=self.task)
        response = self.save_model(f"{self.second.pk}:same")
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "tasks/model_propagation.html")
        self.assertEqual(response.context["form"]["model"].value(), f"{self.second.pk}:same")
        for value in ("all", "automatic", "none"):
            self.assertContains(response, f'value="{value}"')
        self.task.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual((self.task.model_id, child.model_id), ("", ""))
        self.assertEqual(self.task.stage_version, 0)
        self.assertEqual(self.client.post(self.url, {
            "model": f"{self.second.pk}:same", "propagation": "invalid",
            "version": 0, "stage_version": 0,
        }).status_code, 400)
        self.assertEqual(self.client.post(self.url, {
            "model": f"{self.second.pk}:same", "propagation": "none",
            "version": 0, "stage_version": 0,
        }).status_code, 302)
        self.task.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual((self.task.model_endpoint_id, self.task.model_id), (self.second.pk, "same"))
        self.assertEqual(child.model_id, "")
        self.assertEqual(self.client.post(self.url, {
            "model": f"{self.second.pk}:same", "propagation": "all",
            "version": 0, "stage_version": 0,
        }).status_code, 409)
        child.refresh_from_db()
        self.assertEqual(child.model_id, "")

    def test_propagation_choices_include_nested_children_and_preserve_unaffected_preferences(self):
        for propagation in ("all", "automatic", "none"):
            with self.subTest(propagation=propagation):
                parent = Task.objects.create(
                    title="Parent", request="r", model_endpoint=self.second, model_id="same",
                )
                automatic = Task.objects.create(title="Automatic child", request="r", parent=parent)
                pinned = Task.objects.create(
                    title="Pinned child", request="r", parent=parent,
                    model_endpoint=self.first, model_id="same",
                )
                nested = Task.objects.create(title="Nested child", request="r", parent=pinned)
                unchanged = Task.objects.create(
                    title="Already selected", request="r", parent=parent,
                    model_endpoint=self.second, model_id="same",
                )
                response = self.client.post(reverse("set_task_model", args=[parent.pk]), {
                    "model": f"{self.second.pk}:same", "propagation": propagation,
                    "version": 0, "stage_version": 0,
                })
                self.assertEqual(response.status_code, 302)
                for child in (automatic, pinned, nested, unchanged):
                    previous_endpoint = child.model_endpoint_id
                    should_change = (
                            propagation == "all" and child != unchanged
                            or propagation == "automatic" and child in (automatic, nested)
                    )
                    child.refresh_from_db()
                    self.assertEqual(
                        (child.model_endpoint_id, child.model_id, child.stage_version),
                        (self.second.pk if should_change else previous_endpoint,
                         "same" if should_change or previous_endpoint else "", int(should_change)),
                    )
                parent.refresh_from_db()
                self.assertEqual(parent.stage_version, 0)
                self.task.refresh_from_db()
                self.assertEqual((self.task.model_endpoint_id, self.task.model_id), (None, ""))

    def test_propagating_automatic_preserves_child_workflow_routing_and_existing_runs(self):
        Task.objects.filter(pk=self.task.pk).update(model_endpoint=self.second, model_id="same")
        for status in (AgentRun.Status.PENDING, AgentRun.Status.RUNNING):
            child = Task.objects.create(
                title=f"Child {status}", request="r", plan="p", parent=self.task,
                stage=Task.Stage.DEVELOPER, approval_state=Task.ApprovalState.PLAN_APPROVED,
                model_endpoint=self.second, model_id="same",
                selected_acp_endpoint=self.first,
            )
            AgentRun.objects.create(
                task=child, task_version=child.version, status=status,
                acp_endpoint=self.second, model_id="same",
            )
        workflow_fields = ("pk", "version", "stage", "approval_state", "status", "work_cycle",
                           "selected_acp_endpoint_id")
        before = list(self.task.children.order_by("pk").values_list(*workflow_fields))
        runs_before = list(AgentRun.objects.order_by("pk").values_list(
            "pk", "status", "acp_endpoint_id", "model_id",
        ))
        with patch("tasks.agent_scheduler.wake_scheduler") as wake:
            response = self.client.post(self.url, {
                "model": "", "propagation": "all", "version": 0, "stage_version": 0,
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(list(self.task.children.order_by("pk").values_list(*workflow_fields)), before)
        self.assertEqual(list(AgentRun.objects.order_by("pk").values_list(
            "pk", "status", "acp_endpoint_id", "model_id",
        )), runs_before)
        self.assertFalse(self.task.children.exclude(model_endpoint=None, model_id="").exists())
        self.assertFalse(self.task.approvals.exists())
        wake.assert_not_called()


class ModelSessionTests(TransactionTestCase):
    def setUp(self):
        self.endpoint = AcpEndpoint.objects.create(name="Worker", worker_id="model-session-worker")
        self.task = Task.objects.create(title="Work", request="r")
        self.run = AgentRun.objects.create(task=self.task, task_version=0, model_id="chosen:model")
        self.connection = AsyncMock()
        self.session = NewSessionResponse.model_validate({
            "sessionId": "session", "configOptions": [model_option(grouped=True)],
        })

    def configure(self):
        async_to_sync(configure_run_model)(self.connection, self.session, self.run.pk, self.endpoint)

    def test_grouped_model_discovery_and_selection_are_applied_before_prompting(self):
        self.connection.set_config_option.return_value = SetSessionConfigOptionResponse.model_validate({
            "configOptions": [model_option("chosen:model")],
        })
        self.configure()
        self.connection.set_config_option.assert_awaited_once_with(
            config_id="provider-model", session_id="session", value="chosen:model",
        )
        self.endpoint.refresh_from_db()
        self.assertEqual(self.endpoint.available_models[1], {"id": "chosen:model", "name": "Chosen model"})
        self.assertIsNotNone(self.endpoint.models_checked_at)
        self.assertTrue(self.run.events.filter(kind="status", content__contains="Using requested model").exists())

    def test_automatic_does_not_change_the_session_model(self):
        AgentRun.objects.filter(pk=self.run.pk).update(model_id="")
        self.configure()
        self.connection.set_config_option.assert_not_awaited()

    def test_rejected_unavailable_and_unconfirmed_models_warn_instead_of_failing(self):
        for mode in ("rejected", "unavailable", "unconfirmed", "timeout"):
            with self.subTest(mode=mode):
                self.connection.reset_mock(side_effect=True, return_value=True)
                AgentRun.objects.filter(pk=self.run.pk).update(model_id="missing" if mode == "unavailable" else "chosen:model")
                if mode == "rejected":
                    self.connection.set_config_option.side_effect = ValueError("Model rejected")
                elif mode == "timeout":
                    self.connection.set_config_option.side_effect = asyncio.TimeoutError()
                else:
                    self.connection.set_config_option.return_value = SetSessionConfigOptionResponse.model_validate({
                        "configOptions": [model_option()],
                    })
                self.configure()
                self.assertIn("Continuing with", self.run.events.latest("pk").content)
                self.assertEqual(self.run.events.latest("pk").kind, "warning")

    def test_workers_without_model_support_continue_without_configuration(self):
        self.session = NewSessionResponse(session_id="session")
        self.configure()
        self.connection.set_config_option.assert_not_awaited()
        self.assertEqual(self.run.events.get().kind, "warning")

    def test_invalid_catalogs_are_reported_without_interrupting_work(self):
        option = model_option()
        option["options"][0]["value"] = ""
        self.session = NewSessionResponse.model_validate({"sessionId": "session", "configOptions": [option]})
        with self.assertRaisesMessage(ValueError, "invalid model ID"):
            session_models(self.session)
        self.configure()
        self.assertEqual(self.run.events.get().kind, "warning")

    def test_repeated_model_ids_are_deduplicated_in_flat_and_grouped_catalogs(self):
        for grouped in (False, True):
            with self.subTest(grouped=grouped):
                option = model_option(grouped=grouped)
                duplicate = {"value": "chosen:model", "name": "Alternative label"}
                if grouped:
                    option["options"].append({"group": "other", "name": "Other", "options": [duplicate]})
                else:
                    option["options"].append(duplicate)
                session = NewSessionResponse.model_validate({"sessionId": "session", "configOptions": [option]})
                models, selector = session_models(session)
                self.assertEqual(models, [
                    {"id": "default", "name": "Worker default"},
                    {"id": "chosen:model", "name": "Chosen model"},
                ])
                self.assertEqual(selector.id, "provider-model")

    def test_repeated_model_ids_do_not_prevent_selection_or_confirmation(self):
        option = model_option()
        option["options"].extend(option["options"][:])
        self.session = NewSessionResponse.model_validate({"sessionId": "session", "configOptions": [option]})
        option["currentValue"] = "chosen:model"
        self.connection.set_config_option.return_value = SetSessionConfigOptionResponse.model_validate({
            "configOptions": [option],
        })
        self.configure()
        self.connection.set_config_option.assert_awaited_once()
        self.assertFalse(self.run.events.filter(kind="warning").exists())
        self.endpoint.refresh_from_db()
        self.assertEqual(len(self.endpoint.available_models), 2)

    def test_connection_check_discovers_models_without_a_task_prompt(self):
        register_test_presence(self.endpoint)
        self.connection.initialize.return_value = InitializeResponse(protocol_version=PROTOCOL_VERSION)
        option = model_option()
        option["options"].extend(option["options"][:])
        self.connection.new_session.return_value = NewSessionResponse.model_validate({
            "sessionId": "session", "configOptions": [option],
        })
        writer = Mock()
        writer.wait_closed = AsyncMock()
        with (
            patch("tasks.acp.open_worker", new_callable=AsyncMock, return_value=(Mock(), writer)),
            patch("tasks.acp.connect_worker", return_value=self.connection),
        ):
            check_endpoint_connection(self.endpoint)
        self.connection.new_session.assert_awaited_once()
        self.connection.prompt.assert_not_awaited()
        self.connection.close.assert_awaited_once()
        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()
        self.endpoint.refresh_from_db()
        self.assertEqual(len(self.endpoint.available_models), 2)
