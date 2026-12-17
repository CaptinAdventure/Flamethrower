import json
import tempfile
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from pathlib import Path
from unittest.mock import patch

from flamethrower.launcher import prepare_storage
from ..models import AgentQuestion, AgentRun, GateDecision, LinkType, PermissionRequest, RunEvent, Task, TaskLink, TaskLinkEvent
from ..views.board import priority_order_token


class TaskSearchTests(TestCase):

    def test_search_filters_title_request_and_plan_across_stages(self):
        title_match = Task.objects.create(title="EXPORT data", request="request")
        request_match = Task.objects.create(title="Request match", request="Add export support", stage=Task.Stage.REVIEW)
        plan_match = Task.objects.create(title="Plan match", request="request", plan="Implement export", stage=Task.Stage.FINISHED, status=Task.Status.DONE)
        abandoned_match = Task.objects.create(title="Abandoned export", request="request", status=Task.Status.ABANDONED)
        Task.objects.create(title="Unrelated task", request="request", plan="plan")

        response = self.client.get(reverse("task_list"), {"q": "  export  "})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["search_query"], "export")
        self.assertEqual(
            [item["task"].pk for item in response.context["items"]],
            [title_match.pk, request_match.pk, plan_match.pk, abandoned_match.pk],
        )
        self.assertContains(response, 'aria-label="Top-level tasks"')
        self.assertContains(response, 'class="summary-task-row ')
        self.assertContains(response, "#%s Plan match" % plan_match.pk)
        self.assertContains(response, "#%s Abandoned export" % abandoned_match.pk)

    def test_task_list_shows_empty_message(self):
        response = self.client.get(reverse("task_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No draft tasks")
        self.assertContains(response, "No active tasks")
        self.assertContains(response, "No finished or abandoned tasks")
        self.assertContains(response, "<thead>", count=1)
        self.assertContains(response, "<tbody>", count=3)

    def test_search_shows_empty_message(self):
        Task.objects.create(title="Unfinished export", request="request")

        response = self.client.get(reverse("task_list"), {"q": "missing"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No matching draft tasks")
        self.assertContains(response, "No matching active tasks")
        self.assertContains(response, "No matching finished or abandoned tasks")

    def test_task_list_keeps_board_and_quick_task_without_acp_card(self):
        response = self.client.get(reverse("task_list"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "ACP endpoints")
        self.assertContains(response, 'id="task-board"')
        self.assertContains(response, 'id="quick-task-form"')
        section_start = '<section class="card quick-task" aria-labelledby="quick-task-heading">'
        self.assertContains(response, section_start, count=1)
        section = response.content.decode().split(section_start, 1)[1].split("</section>", 1)[0]
        self.assertIn('<h2 id="quick-task-heading">Quick task</h2>', section)
        self.assertIn(f'<form method="post" action="{reverse("quick_task")}" id="quick-task-form">', section)
        self.assertIn('<label class="sr-only" for="id_request">Quick task</label>', section)
        self.assertIn('id="quick-task-status"', section)

    def test_header_settings_contains_navigation_and_theme_choices(self):
        response = self.client.get(reverse("task_list"))

        details_start = (
            f'<details class="header-settings" '
            f'data-pending-status-url="{reverse("acp_pending_status")}">'
        )
        self.assertContains(response, details_start, count=1)
        self.assertContains(response, f'href="{reverse("admin:index")}"', count=1)
        self.assertContains(response, f'href="{reverse("acp_list")}"', count=1)
        disclosure = response.content.decode().split(details_start, 1)[1].split("</details>", 1)[0]
        self.assertIn(f'href="{reverse("admin:index")}"', disclosure)
        self.assertIn(f'href="{reverse("acp_list")}"', disclosure)
        self.assertIn(f'href="{reverse("permission_settings")}"', disclosure)
        self.assertIn(f'href="{reverse("credit_reporting")}"', disclosure)
        for choice in ("light", "dark", "system"):
            self.assertIn(f'name="theme" value="{choice}"', disclosure)


class TaskLinkTests(TestCase):
    def setUp(self):
        self.first = Task.objects.create(title="First task", request="request")
        self.second = Task.objects.create(title="Second task", request="request")
        self.third = Task.objects.create(title="Third task", request="request")

    def add_link(self, task, other, link_type, direction="out"):
        return self.client.post(reverse("add_task_link", args=[task.pk]), {
            "relation": f"{link_type.pk}:{direction}",
            "target": other.pk,
        })

    def test_default_link_types_are_available(self):
        self.assertEqual(
            set(LinkType.objects.values_list("name", "outward_description", "inward_description")),
            {
                ("Relates", "relates to", "relates to"),
                ("Duplicate", "duplicates", "is duplicated by"),
                ("Blocks", "blocks", "is blocked by"),
                ("Cloners", "clones", "is cloned by"),
            },
        )

    def test_directional_link_can_be_added(self):
        blocks = LinkType.objects.get(name="Blocks")
        response = self.add_link(self.first, self.second, blocks, "in")
        self.assertEqual(response.status_code, 302)
        link = TaskLink.objects.get()
        self.assertEqual((link.source_id, link.target_id), (self.second.pk, self.first.pk))

    def test_duplicate_and_self_links_are_rejected(self):
        relates = LinkType.objects.get(name="Relates")
        self.assertEqual(self.add_link(self.first, self.second, relates).status_code, 302)
        response = self.add_link(self.second, self.first, relates)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(TaskLink.objects.count(), 1)
        response = self.add_link(self.first, self.first, relates)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(TaskLink.objects.count(), 1)

    def test_reverse_direction_cannot_duplicate_a_directional_link(self):
        blocks = LinkType.objects.get(name="Blocks")
        self.assertEqual(self.add_link(self.first, self.second, blocks).status_code, 302)
        response = self.add_link(self.second, self.first, blocks, "in")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(TaskLink.objects.count(), 1)

    def test_link_can_only_be_removed_from_either_endpoint(self):
        link = TaskLink.objects.create(
            link_type=LinkType.objects.get(name="Duplicate"), source=self.first, target=self.second,
        )
        self.assertEqual(self.client.post(reverse("remove_task_link", args=[self.third.pk, link.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("remove_task_link", args=[self.first.pk, link.pk])).status_code, 405)
        self.assertTrue(TaskLink.objects.filter(pk=link.pk).exists())
        self.assertEqual(self.client.post(reverse("remove_task_link", args=[self.second.pk, link.pk])).status_code, 302)
        self.assertFalse(TaskLink.objects.filter(pk=link.pk).exists())

    def test_unlink_can_return_to_the_detail_page(self):
        link = TaskLink.objects.create(
            link_type=LinkType.objects.get(name="Relates"), source=self.first, target=self.second,
        )
        url = reverse("remove_task_link", args=[self.first.pk, link.pk])
        response = self.client.post(url, {"return_to": "detail"})
        self.assertRedirects(response, reverse("task_detail", args=[self.first.pk]))
        self.assertFalse(TaskLink.objects.filter(pk=link.pk).exists())
        self.assertEqual(TaskLinkEvent.objects.filter(action=TaskLinkEvent.Action.UNLINKED).count(), 1)

    def test_link_and_unlink_history_is_reciprocal_and_preserves_titles(self):
        blocks = LinkType.objects.get(name="Blocks")
        self.add_link(self.first, self.second, blocks)
        link = TaskLink.objects.get()
        event = TaskLinkEvent.objects.get()
        self.assertEqual(event.action, TaskLinkEvent.Action.LINKED)
        Task.objects.filter(pk=self.second.pk).update(title="Renamed task")
        self.assertEqual(
            self.client.post(reverse("remove_task_link", args=[self.second.pk, link.pk])).status_code, 302,
        )
        self.assertEqual(list(TaskLinkEvent.objects.values_list("action", flat=True)), ["unlinked", "linked"])
        for task, description in ((self.first, "blocks"), (self.second, "is blocked by")):
            page = self.client.get(reverse("task_detail", args=[task.pk]))
            history = page.context["link_history"]
            self.assertEqual([item["description"] for item in history], [description, description])
            self.assertEqual(len(page.context["linked_tasks"]), 0)
        first_history = self.client.get(reverse("task_detail", args=[self.first.pk])).context["link_history"]
        self.assertEqual(first_history[1]["title"], "Second task")
        self.assertEqual(first_history[0]["title"], "Renamed task")

    def test_create_linked_task_is_atomic_and_respects_relationship_direction_and_approvals(self):
        blocks = LinkType.objects.get(name="Blocks")
        response = self.client.post(reverse("create_linked_task", args=[self.first.pk]), {
            "relation": f"{blocks.pk}:in", "title": "New linked task", "request": "Requested change",
        })
        self.assertRedirects(response, reverse("task_links", args=[self.first.pk]))
        other = Task.objects.get(title="New linked task")
        self.assertEqual((other.stage, other.approval_state, other.status), (Task.Stage.DRAFT, Task.ApprovalState.DRAFT, Task.Status.READY))
        self.assertEqual(other.request, "Requested change")
        link = TaskLink.objects.get()
        self.assertEqual((link.source_id, link.target_id), (other.pk, self.first.pk))
        self.assertEqual(TaskLinkEvent.objects.count(), 1)

    def test_create_linked_task_validation_does_not_create_work(self):
        response = self.client.post(reverse("create_linked_task", args=[self.first.pk]), {
            "relation": "invalid", "title": "Preserved title", "request": "",
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Task.objects.count(), 3)
        self.assertFalse(TaskLink.objects.exists())
        self.assertFalse(TaskLinkEvent.objects.exists())

    def test_link_history_failure_rolls_back_link_creation_deletion_and_new_task(self):
        relates = LinkType.objects.get(name="Relates")
        with patch("tasks.models.relations.TaskLinkEvent.objects.create", side_effect=RuntimeError("history unavailable")):
            with self.assertRaisesMessage(RuntimeError, "history unavailable"):
                self.add_link(self.first, self.second, relates)
            self.assertFalse(TaskLink.objects.exists())
            with self.assertRaisesMessage(RuntimeError, "history unavailable"):
                self.client.post(reverse("create_linked_task", args=[self.first.pk]), {
                    "relation": f"{relates.pk}:out", "title": "Must roll back", "request": "Request",
                })
            self.assertEqual(Task.objects.count(), 3)
        self.add_link(self.first, self.second, relates)
        link = TaskLink.objects.get()
        with patch("tasks.models.relations.TaskLinkEvent.objects.create", side_effect=RuntimeError("history unavailable")):
            with self.assertRaisesMessage(RuntimeError, "history unavailable"):
                self.client.post(reverse("remove_task_link", args=[self.first.pk, link.pk]))
        self.assertTrue(TaskLink.objects.filter(pk=link.pk).exists())
        self.assertEqual(TaskLinkEvent.objects.count(), 1)

    def test_link_mutations_require_csrf(self):
        relates = LinkType.objects.get(name="Relates")
        self.add_link(self.first, self.second, relates)
        link = TaskLink.objects.get()
        client = Client(enforce_csrf_checks=True)
        for url in (
                reverse("add_task_link", args=[self.first.pk]),
                reverse("create_linked_task", args=[self.first.pk]),
                reverse("remove_task_link", args=[self.first.pk, link.pk]),
        ):
            self.assertEqual(client.post(url, {}).status_code, 403)
        self.assertEqual(TaskLinkEvent.objects.count(), 1)

    def test_link_management_rejects_missing_tasks_and_posts(self):
        manager_url = reverse("task_links", args=[self.first.pk])
        self.assertEqual(self.client.get(reverse("task_links", args=[self.third.pk + 1])).status_code, 404)
        self.assertEqual(self.client.post(manager_url).status_code, 405)

    def test_link_popovers_allow_same_origin_frames_without_relaxing_other_pages(self):
        detail = self.client.get(reverse("task_detail", args=[self.first.pk]))
        self.assertEqual(detail["X-Frame-Options"], "DENY")
        manager = self.client.get(reverse("task_links", args=[self.first.pk]))
        self.assertEqual(manager["X-Frame-Options"], "SAMEORIGIN")
        for name, data in (
                ("add_task_link", {"relation": "invalid", "target": self.second.pk}),
                ("create_linked_task", {"relation": "invalid", "title": "", "request": ""}),
        ):
            response = self.client.post(reverse(name, args=[self.first.pk]), data)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response["X-Frame-Options"], "SAMEORIGIN")


class AdminSiteTests(TestCase):
    def test_admin_requires_authentication(self):
        response = self.client.get(reverse("admin:index"))

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("admin:login"), response.url)

    def test_superuser_can_view_registered_models_read_only(self):
        user = get_user_model().objects.create_superuser(
            username="admin",
            email="admin@example.com",
            password="test-password",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("admin:tasks_task_changelist"))

        self.assertEqual(response.status_code, 200)


class TaskIndexTests(TestCase):
    def test_running_indicator_tracks_task_and_child_runs(self):
        epic = Task.objects.create(title="Epic", request="r", kind=Task.Kind.EPIC)
        child = Task.objects.create(title="Child", request="r", parent=epic)
        other = Task.objects.create(title="Standalone", request="r")
        child_run = AgentRun.objects.create(
            task=child, task_version=0, status=AgentRun.Status.PENDING,
            request_snapshot="r", plan_snapshot="p",
        )
        own_run = AgentRun.objects.create(
            task=other, task_version=0, status=AgentRun.Status.COMPLETED,
            request_snapshot="r", plan_snapshot="p",
        )
        for status in (*AgentRun.EXECUTING, AgentRun.Status.PENDING, AgentRun.Status.INTERRUPTED, AgentRun.Status.COMPLETED):
            with self.subTest(status=status):
                AgentRun.objects.filter(pk=child_run.pk).update(status=status)
                page = self.client.get(reverse("task_list"))
                marked = [item["task"].pk for item in page.context["items"] if item["task"].has_executing_run]
                self.assertEqual(marked, [epic.pk] if status in AgentRun.EXECUTING else [])
                if status in AgentRun.EXECUTING:
                    self.assertContains(page, 'class="status-dot status-dot-green task-executing-dot"', count=1)
                    self.assertContains(page, "Agent run active on this task or a child.")
                else:
                    self.assertNotContains(page, "task-executing-dot")

        AgentRun.objects.filter(pk=own_run.pk).update(status=AgentRun.Status.RUNNING, cancel_requested=True)
        page = self.client.get(reverse("task_list"))
        self.assertEqual([item["task"].pk for item in page.context["items"] if item["task"].has_executing_run], [other.pk])
        html = page.content.decode()
        start = html.index('<td class="task-summary">', html.index(f'data-task-id="{other.pk}"'))
        self.assertLess(html.index("task-executing-dot", start), html.index('class="task-summary-title">Standalone</span>', start))

    def test_running_indicator_appears_in_epic_and_linked_task_lists(self):
        epic = Task.objects.create(title="Epic", request="r", kind=Task.Kind.EPIC)
        child = Task.objects.create(title="Child", request="r", parent=epic)
        host = Task.objects.create(title="Host", request="r")
        AgentRun.objects.create(
            task=child, task_version=0, status=AgentRun.Status.RUNNING,
            request_snapshot="r", plan_snapshot="p",
        )
        TaskLink.objects.create(source=host, target=epic, link_type=LinkType.objects.get(name="Relates"))
        for name, task in (("task_detail", epic), ("task_detail", host), ("task_links", host)):
            with self.subTest(page=name, task=task.pk):
                page = self.client.get(reverse(name, args=[task.pk]))
                self.assertContains(page, 'class="status-dot status-dot-green task-executing-dot"', count=1)
                if name == "task_links":
                    self.assertContains(page, f'data-task-detail-url="{reverse("task_links", args=[task.pk])}"')
                    self.assertContains(page, "tasks/live.js")

    @patch("tasks.views.detail.suggestions")
    def test_running_indicator_appears_in_similar_tasks(self, suggestions):
        host = Task.objects.create(title="Host", request="r")
        candidate = Task.objects.create(title="Candidate", request="r")
        AgentRun.objects.create(
            task=candidate, task_version=0, status=AgentRun.Status.RUNNING,
            request_snapshot="r", plan_snapshot="p",
        )
        suggestions.return_value = [{"task": candidate, "score": 0.9}]
        page = self.client.get(reverse("task_detail", args=[host.pk]))
        self.assertContains(page, 'class="status-dot status-dot-green task-executing-dot"', count=1)

    def test_kind_and_stage_share_a_cell_on_the_index(self):
        task = Task.objects.create(title="Example", request="r", kind=Task.Kind.EPIC, stage=Task.Stage.ARCHITECT)
        page = self.client.get(reverse("task_list"))
        self.assertContains(
            page,
            f'<td class="task-kind">{task.get_stage_display()}<div class="muted">{task.get_kind_display()}</div></td>',
            html=True,
        )
        self.assertNotContains(page, 'class="task-row-stage"')
        self.assertContains(page, "?sort=kind&amp;direction=asc")
        self.assertContains(page, "?sort=stage&amp;direction=asc")
        for column in ("kind", "stage"):
            page = self.client.get(reverse("task_list"), {"sort": column})
            self.assertContains(page, f'aria-label="Stage and kind, sorted by {column} ascending"')

    def test_top_level_tasks_do_not_show_child_status_counts(self):
        epic = Task.objects.create(title="Epic", request="request", kind=Task.Kind.EPIC)
        children = [
            Task.objects.create(title=f"Child {status}", request="request", parent=epic, status=status)
            for status in Task.Status.values
        ]
        Task.objects.create(title="Grandchild", request="request", parent=children[0], status=Task.Status.READY)
        standalone = Task.objects.create(title="Standalone", request="request")
        response = self.client.get(reverse("task_list"))
        self.assertEqual([item["task"].pk for item in response.context["items"]], [epic.pk, standalone.pk])
        self.assertNotContains(response, 'class="child-count"')
        for column in ("pending", "ready", "finished"):
            self.assertNotContains(response, f"sort={column}")
        self.assertContains(response, "<thead>", count=1)
        self.assertNotContains(response, "Grandchild")
        for child in children:
            self.assertNotContains(response, child.title)
        searched = self.client.get(reverse("task_list"), {"q": "Child"})
        self.assertContains(searched, "No matching active tasks")
        searched = self.client.get(reverse("task_list"), {"q": "Epic"})
        self.assertEqual(searched.context["items"][0]["task"].pk, epic.pk)
        self.assertNotContains(searched, 'data-priority-row')
        self.assertNotContains(searched, 'class="priority-actions"')

    def test_finished_and_abandoned_tasks_are_separate_and_keep_attention(self):
        ready = Task.objects.create(title="Ready", request="r", stage=Task.Stage.REVIEW)
        abandoned = Task.objects.create(title="Abandoned", request="r", status=Task.Status.ABANDONED)
        finished = Task.objects.create(title="Finished", request="r", status=Task.Status.DONE, stage=Task.Stage.FINISHED)
        AgentRun.objects.create(task=ready, task_version=ready.version, request_snapshot="r", plan_snapshot="p", status=AgentRun.Status.WAITING)
        response = self.client.get(reverse("task_list"))
        self.assertEqual([item["task"].pk for item in response.context["items"]], [ready.pk, abandoned.pk, finished.pk])
        self.assertEqual([item["task"].pk for item in response.context["active_items"]], [ready.pk])
        self.assertFalse(response.context["draft_items"])
        self.assertEqual([item["task"].pk for item in response.context["closed_items"]], [abandoned.pk, finished.pk])
        self.assertEqual(response.context["items"][0]["attention"], "Permission required")
        self.assertContains(response, 'class="summary-task-row stage-review ')
        self.assertContains(response, 'class="summary-task-row stage-finished ')
        self.assertContains(response, 'aria-label="Top-level tasks"')
        self.assertContains(response, "<thead>", count=1)
        self.assertContains(response, "<tbody>", count=3)
        self.assertContains(response, '<th scope="rowgroup" colspan="5">Draft tasks</th>', html=True)
        self.assertContains(response, '<th scope="rowgroup" colspan="5">Active tasks</th>', html=True)
        self.assertContains(response, '<th scope="rowgroup" colspan="5">Finished and abandoned tasks</th>', html=True)
        self.assertNotContains(response, 'class="child-count"')
        self.assertNotContains(response, f'Move task #{finished.pk} up')
        self.assertNotContains(response, f'Move task #{abandoned.pk} up')
        self.assertContains(response, f'Move task #{ready.pk} up')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertContains(response, f'name="order_token" value="{response.context["order_token"]}"')

    def test_draft_section_uses_status_not_stage(self):
        non_accepted = Task.objects.create(
            title="Awaiting acceptance", request="r", stage=Task.Stage.IMPLEMENTATION,
            status=Task.Status.NON_ACCEPTED,
        )
        ready_draft = Task.objects.create(title="Ready draft-stage task", request="r", stage=Task.Stage.DRAFT)
        blocked_draft = Task.objects.create(
            title="Blocked draft-stage task", request="r", stage=Task.Stage.DRAFT,
            status=Task.Status.BLOCKED,
        )

        page = self.client.get(reverse("task_list"))

        self.assertEqual([item["task"].pk for item in page.context["draft_items"]], [non_accepted.pk])
        self.assertEqual(
            [item["task"].pk for item in page.context["active_items"]],
            [ready_draft.pk, blocked_draft.pk],
        )
        self.assertEqual(page.context["closed_items"], [])
        html = page.content.decode()
        draft_rows, remaining_rows = html.split('<th scope="rowgroup" colspan="5">Active tasks</th>', 1)
        self.assertIn("Awaiting acceptance", draft_rows)
        self.assertNotIn("Ready draft-stage task", draft_rows)
        self.assertIn("Ready draft-stage task", remaining_rows)
        self.assertIn("Blocked draft-stage task", remaining_rows)

    def test_column_sorting_and_search_preserve_separate_lists(self):
        a = Task.objects.create(title="Beta work", request="r", stage=Task.Stage.TESTING)
        b = Task.objects.create(title="Alpha work", request="r", kind=Task.Kind.EPIC, stage=Task.Stage.ARCHITECT, status=Task.Status.BLOCKED)
        c = Task.objects.create(title="Charlie work", request="r", stage=Task.Stage.DEVELOPER, status=Task.Status.NON_ACCEPTED)
        d = Task.objects.create(title="Delta work", request="r", stage=Task.Stage.DRAFT)
        closed = Task.objects.create(title="Closed work", request="r", status=Task.Status.DONE)
        for parent, status, count in (
                (a, Task.Status.BLOCKED, 1), (a, Task.Status.DONE, 1),
                (b, Task.Status.NON_ACCEPTED, 10), (b, Task.Status.READY, 1),
                (c, Task.Status.READY, 2), (c, Task.Status.ABANDONED, 2),
        ):
            for index in range(count):
                Task.objects.create(title=f"Child {index}", request="r", parent=parent, status=status)
        expected = {
            "id": ([a, b, d], [d, b, a]),
            "title": ([b, a, d], [d, a, b]),
            "kind": ([b, a, d], [a, d, b]),
            "stage": ([b, d, a], [a, d, b]),
            "status": ([b, a, d], [a, d, b]),
        }
        for column, orders in expected.items():
            for direction, order in zip(("asc", "desc"), orders):
                with self.subTest(column=column, direction=direction):
                    page = self.client.get(reverse("task_list"), {"q": "work", "sort": column, "direction": direction})
                    self.assertEqual([item["task"].pk for item in page.context["active_items"]], [task.pk for task in order])
                    self.assertEqual([item["task"].pk for item in page.context["draft_items"]], [c.pk])
                    self.assertEqual([item["task"].pk for item in page.context["closed_items"]], [closed.pk])
                    self.assertContains(page, f'aria-sort="{"ascending" if direction == "asc" else "descending"}"', count=1)
                    self.assertNotContains(page, "data-priority-row")
                    next_direction = "desc" if direction == "asc" else "asc"
                    self.assertContains(page, f"?sort={column}&amp;direction={next_direction}&amp;q=work")
        page = self.client.get(reverse("task_list"), {"sort": "title"})
        html = page.content.decode()
        draft_table, remaining_table = html.split('<th scope="rowgroup" colspan="5">Active tasks</th>', 1)
        active_table, closed_table = remaining_table.split(
            '<th scope="rowgroup" colspan="5">Finished and abandoned tasks</th>', 1,
        )
        self.assertIn("Charlie work", draft_table)
        self.assertNotIn("Alpha work", draft_table)
        self.assertLess(active_table.index("Alpha work"), active_table.index("Beta work"))
        self.assertLess(active_table.index("Beta work"), active_table.index("Delta work"))
        self.assertNotIn("Closed work", active_table)
        self.assertIn("Closed work", closed_table)
        self.assertNotIn("Beta work", closed_table)
        Task.objects.filter(pk=closed.pk).update(status=Task.Status.READY, stage=Task.Stage.DEVELOPER)
        page = self.client.get(reverse("task_list"))
        self.assertIn(closed.pk, [item["task"].pk for item in page.context["active_items"]])
        self.assertFalse(page.context["closed_items"])

    def test_arrow_and_drag_reordering_stay_within_each_section(self):
        draft_first = Task.objects.create(title="Draft first", request="r", status=Task.Status.NON_ACCEPTED)
        ready_draft = Task.objects.create(title="Ready draft-stage task", request="r", stage=Task.Stage.DRAFT)
        draft_second = Task.objects.create(title="Draft second", request="r", status=Task.Status.NON_ACCEPTED)
        blocked = Task.objects.create(title="Blocked task", request="r", status=Task.Status.BLOCKED)
        closed = Task.objects.create(title="Closed task", request="r", status=Task.Status.DONE)

        def reorder(task, direction, target=None):
            tasks = list(Task.objects.filter(parent__isnull=True).order_by("priority", "pk"))
            data = {"order_token": priority_order_token(tasks), "direction": direction}
            if target is not None:
                data["target"] = target.pk
            return self.client.post(reverse("reorder_task", args=[task.pk]), data)

        def section_order(statuses):
            return list(
                Task.objects.filter(parent__isnull=True, status__in=statuses)
                .order_by("priority", "pk").values_list("pk", flat=True)
            )

        self.assertEqual(reorder(draft_second, "up").status_code, 302)
        self.assertEqual(
            section_order([Task.Status.NON_ACCEPTED]),
            [draft_second.pk, draft_first.pk],
        )
        self.assertEqual(reorder(draft_first, "before", draft_second).status_code, 302)
        self.assertEqual(
            section_order([Task.Status.NON_ACCEPTED]),
            [draft_first.pk, draft_second.pk],
        )

        self.assertEqual(reorder(blocked, "up").status_code, 302)
        self.assertEqual(
            section_order([Task.Status.READY, Task.Status.BLOCKED]),
            [blocked.pk, ready_draft.pk],
        )
        self.assertEqual(reorder(blocked, "after", ready_draft).status_code, 302)
        self.assertEqual(
            section_order([Task.Status.READY, Task.Status.BLOCKED]),
            [ready_draft.pk, blocked.pk],
        )
        self.assertEqual(reorder(draft_first, "after", ready_draft).status_code, 400)
        self.assertEqual(reorder(ready_draft, "before", draft_second).status_code, 400)
        self.assertEqual(
            Task.objects.get(pk=closed.pk).status,
            Task.Status.DONE,
        )

    def test_column_sort_disables_priority_controls(self):
        Task.objects.create(title="Task", request="r")
        page = self.client.get(reverse("task_list"), {"sort": "title"})
        self.assertContains(page, "priority order")
        self.assertNotContains(page, "data-priority-row")
        self.assertNotContains(page, 'class="priority-actions"')
        page = self.client.get(reverse("task_list"), {"sort": "unknown"})
        self.assertContains(page, "data-priority-row")

    def test_epic_row_highlights_interrupted_child_and_clears_after_acknowledgement(self):
        epic = Task.objects.create(
            title="Epic", request="r", kind=Task.Kind.EPIC, stage=Task.Stage.IMPLEMENTATION,
            approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        child = Task.objects.create(title="Child", request="r", parent=epic, stage=Task.Stage.DEVELOPER)
        run = AgentRun.objects.create(
            task=child, stage=Task.Stage.DEVELOPER, task_version=child.version,
            request_snapshot="r", plan_snapshot="p", status=AgentRun.Status.INTERRUPTED,
        )
        for query in ({}, {"q": "Epic"}):
            page = self.client.get(reverse("task_list"), query)
            self.assertContains(page, "attention needs-attention")
            self.assertContains(
                page, f'<div class="attention-label">Subtask <a href="{reverse("task_detail", args=[child.pk])}">'
                      f'#{child.pk}</a>: Inspect interruption</div>', html=True,
            )
            self.assertEqual(page.context["items"][0]["children_needing_attention"][0]["task"].pk, child.pk)
        self.client.post(reverse("acknowledge_run", args=[run.pk]))
        page = self.client.get(reverse("task_list"))
        self.assertContains(page, "Workflow paused")
        self.assertNotContains(page, "Inspect interruption")
        Task.objects.filter(pk=child.pk).update(automatic_pause_reason="")
        page = self.client.get(reverse("task_list"))
        self.assertNotContains(page, "needs-attention")
        self.assertNotContains(page, "Inspect interruption")

    def test_epic_child_attention_reflects_current_waits_and_pauses(self):
        epic = Task.objects.create(
            title="Epic", request="r", kind=Task.Kind.EPIC, stage=Task.Stage.IMPLEMENTATION,
            approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        child = Task.objects.create(title="Child", request="r", parent=epic, stage=Task.Stage.DEVELOPER)
        run = AgentRun.objects.create(
            task=child, stage=Task.Stage.DEVELOPER, task_version=child.version,
            request_snapshot="r", plan_snapshot="p", status=AgentRun.Status.RUNNING,
        )
        self.assertNotContains(self.client.get(reverse("task_list")), "needs-attention")
        permission = PermissionRequest.objects.create(run=run, tool_call={}, options=[])
        self.assertContains(self.client.get(reverse("task_list")), "Permission required")
        permission.resolved = True
        permission.save(update_fields=["resolved"])
        question = AgentQuestion.objects.create(run=run, message="Question", schema={}, source="fallback")
        self.assertContains(self.client.get(reverse("task_list")), "Answer required")
        question.outcome = AgentQuestion.Outcome.ANSWERED
        question.save(update_fields=["outcome"])
        Task.objects.filter(pk=child.pk).update(automatic_pause_reason="Inspect result")
        self.assertContains(self.client.get(reverse("task_list")), "Workflow paused")
        Task.objects.filter(pk=child.pk).update(automatic_pause_reason="", status=Task.Status.BLOCKED)
        self.assertContains(self.client.get(reverse("task_list")), "Blocked")
        Task.objects.filter(pk=child.pk).update(status=Task.Status.DONE)
        self.assertNotContains(self.client.get(reverse("task_list")), "needs-attention")

    def test_running_and_pending_children_do_not_trigger_attention(self):
        epic = Task.objects.create(
            title="Epic", request="r", kind=Task.Kind.EPIC, stage=Task.Stage.IMPLEMENTATION,
            approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        child = Task.objects.create(title="Child", request="r", parent=epic, stage=Task.Stage.DEVELOPER)
        previous = AgentRun.objects.create(
            task=child, stage=Task.Stage.DEVELOPER, task_version=child.version,
            request_snapshot="r", plan_snapshot="p", status=AgentRun.Status.ACKNOWLEDGED,
        )
        AgentRun.objects.create(
            task=child, stage=Task.Stage.DEVELOPER, task_version=child.version,
            request_snapshot="r", plan_snapshot="p", status=AgentRun.Status.PENDING,
        )
        self.assertNotContains(self.client.get(reverse("task_list")), "needs-attention")
        previous.status = AgentRun.Status.INTERRUPTED
        previous.save(update_fields=["status"])
        self.assertContains(self.client.get(reverse("task_list")), "Inspect interruption")

    def test_multiple_attention_reasons_include_count(self):
        epic = Task.objects.create(
            title="Epic", request="r", kind=Task.Kind.EPIC, stage=Task.Stage.IMPLEMENTATION,
            approval_state=Task.ApprovalState.PLAN_APPROVED,
        )
        child = Task.objects.create(title="First", request="r", parent=epic, status=Task.Status.BLOCKED)
        Task.objects.create(title="Second", request="r", parent=epic, automatic_pause_reason="Review")
        page = self.client.get(reverse("task_list"))
        self.assertContains(
            page, f'<div class="attention-label">Subtask <a href="{reverse("task_detail", args=[child.pk])}">'
                  f'#{child.pk}</a>: Blocked (and 1 more)</div>', html=True,
        )


class GateRecommendationTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(
            title="Change", request="request", plan="plan", approval_state=Task.ApprovalState.PLAN_APPROVED,
            stage=Task.Stage.TESTING, version=2,
        )

    def run_with_report(self, report, stage=Task.Stage.TESTING):
        run = AgentRun.objects.create(
            task=self.task, task_version=2, request_snapshot="r", plan_snapshot="p", status="completed", stage=stage,
        )
        RunEvent.objects.create(run=run, kind="tool", content="{}")
        for chunk in (report[:30], report[30:]):
            RunEvent.objects.create(run=run, kind="message", content=chunk)
        return run

    def recommendation(self, result="passed", action="advance"):
        data = {
            "result": result, "recommendation": action, "summary": "Checks completed",
            "evidence": "test command: 34 passed", "untested": "Browser rendering", "reason": "Checks match the plan",
        }
        return "Final report\nFLAMETHROWER_GATE_RECOMMENDATION\n" + json.dumps(data) + "\nEND_FLAMETHROWER_GATE_RECOMMENDATION"

    def acceptance_data(self):
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        return page, page.context["recommendation_form"].initial

    def test_report_prose_is_visible_above_structured_evidence(self):
        report = self.recommendation(result="failed", action="rework").replace(
            "Final report", "Finding: `app.css:267` breaks hover feedback. <script>alert(1)</script>",
        )
        self.run_with_report(report)
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        html = page.content.decode()
        narrative = html.index("<h3>Additional agent report</h3>")
        evidence = html.index("<h3>Evidence</h3>", narrative)
        self.assertIn("app.css:267", html[narrative:evidence])
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertContains(page, "Full final agent report")
        self.assertEqual(page.context["current_report"]["recommendation"]["evidence"], "test command: 34 passed")

    def test_explicit_passing_recommendation_advances_automatically_and_is_recorded(self):
        run = self.run_with_report(self.recommendation())
        from ..automation import continue_automatic_run

        continue_automatic_run(run.pk)
        self.task.refresh_from_db()
        self.assertEqual(self.task.stage, Task.Stage.FINISHED)
        decision = self.task.gate_decisions.get()
        self.assertEqual(decision.source_run, run)
        self.assertEqual(decision.result, GateDecision.Result.PASSED)
        self.assertTrue(decision.advanced)
        self.assertTrue(decision.automatic)
        self.assertIn("Browser rendering", decision.evidence)

    def test_inline_gate_markers_are_recorded_and_advance(self):
        from ..automation import continue_automatic_run

        report = self.recommendation().replace("FLAMETHROWER_GATE_RECOMMENDATION\n", "FLAMETHROWER_GATE_RECOMMENDATION ", 1)
        report = report.replace("\nEND_FLAMETHROWER_GATE_RECOMMENDATION", " END_FLAMETHROWER_GATE_RECOMMENDATION")
        run = self.run_with_report(report)
        continue_automatic_run(run.pk)
        self.task.refresh_from_db()
        self.assertEqual(self.task.stage, Task.Stage.FINISHED)
        self.assertEqual(self.task.gate_decisions.get().source_run, run)

    def test_gate_without_closing_marker_records_failed_recommendation(self):
        from ..automation import continue_automatic_run

        report = self.recommendation(result="failed", action="hold").removesuffix("\nEND_FLAMETHROWER_GATE_RECOMMENDATION")
        run = self.run_with_report(report)
        continue_automatic_run(run.pk)
        self.task.refresh_from_db()
        self.assertEqual(self.task.stage, Task.Stage.TESTING)
        self.assertIn("manual decision", self.task.automatic_pause_reason)
        decision = self.task.gate_decisions.get()
        self.assertEqual(decision.source_run, run)
        self.assertEqual(decision.result, GateDecision.Result.FAILED)
        self.assertFalse(decision.advanced)
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertNotContains(page, "Recorded evidence")
        self.assertContains(page, "Agent recommends hold")

    def test_passing_review_recommendation_finishes_automatically(self):
        self.task.stage = Task.Stage.REVIEW
        self.task.save()
        run = self.run_with_report(self.recommendation(), stage=Task.Stage.REVIEW)
        from ..automation import continue_automatic_run

        continue_automatic_run(run.pk)
        self.task.refresh_from_db()
        self.assertTrue(self.task.finished)
        decision = self.task.gate_decisions.get()
        self.assertEqual(decision.source_run, run)
        self.assertTrue(decision.automatic)

    def test_reopening_a_task_requires_fresh_testing_evidence(self):
        run = self.run_with_report(self.recommendation())
        from ..automation import continue_automatic_run

        continue_automatic_run(run.pk)
        self.task.refresh_from_db()
        self.assertEqual(self.client.post(reverse("reopen_task", args=[self.task.pk]), {
            "version": self.task.version, "stage_version": self.task.stage_version,
        }).status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual((self.task.stage, self.task.work_cycle), (Task.Stage.TESTING, 1))
        page = self.client.get(reverse("task_detail", args=[self.task.pk]))
        self.assertIsNone(page.context["current_report"])
        self.assertEqual(self.task.gate_decisions.get().work_cycle, 0)

    def test_old_report_is_visible_but_no_pass_is_inferred(self):
        run = self.run_with_report("34 tests passed. Browser rendering was not tested.")
        from ..automation import continue_automatic_run

        continue_automatic_run(run.pk)
        page, values = self.acceptance_data()
        self.assertEqual(page.context["gate_form"].initial.get("result"), None)
        self.assertIn("34 tests passed", page.context["gate_form"].initial["evidence"])
        self.assertEqual(self.client.post(reverse("accept_recommendation", args=[self.task.pk]), values).status_code, 409)

    def test_failed_rework_recommendation_returns_to_developer(self):
        run = self.run_with_report(self.recommendation(result="failed", action="rework"))
        from ..automation import continue_automatic_run

        continue_automatic_run(run.pk)
        self.task.refresh_from_db()
        self.assertEqual((self.task.stage, self.task.work_cycle), (Task.Stage.DEVELOPER, 1))
        self.assertIn("test command: 34 passed", self.task.rework_note)
        decision = self.task.gate_decisions.get()
        self.assertEqual(decision.source_run, run)
        self.assertFalse(decision.advanced)
        self.assertTrue(decision.automatic)

    def test_failed_advance_recommendation_is_recorded_but_requires_human_action(self):
        run = self.run_with_report(self.recommendation(result="failed", action="hold"))
        from ..automation import continue_automatic_run

        continue_automatic_run(run.pk)
        self.task.refresh_from_db()
        self.assertEqual(self.task.stage, Task.Stage.TESTING)
        self.assertIn("manual decision", self.task.automatic_pause_reason)
        decision = self.task.gate_decisions.get()
        self.assertEqual(decision.source_run, run)
        self.assertEqual(decision.result, GateDecision.Result.FAILED)
        self.assertTrue(decision.automatic)
        self.assertFalse(decision.advanced)

    def test_malformed_recommendation_does_not_invent_a_result(self):
        run = self.run_with_report(
            'FLAMETHROWER_GATE_RECOMMENDATION\n{"result":"passed"}\nEND_FLAMETHROWER_GATE_RECOMMENDATION',
        )
        from ..automation import continue_automatic_run

        continue_automatic_run(run.pk)
        self.task.refresh_from_db()
        self.assertEqual(self.task.stage, Task.Stage.TESTING)
        self.assertIn("missing or invalid", self.task.automatic_pause_reason)
        self.assertFalse(self.task.gate_decisions.exists())

    def test_outdated_run_or_changed_report_cannot_be_accepted(self):
        old = self.run_with_report(self.recommendation())
        _, values = self.acceptance_data()
        RunEvent.objects.create(run=old, kind="message", content="changed")
        self.assertEqual(self.client.post(reverse("accept_recommendation", args=[self.task.pk]), values).status_code, 409)
        self.run_with_report(self.recommendation())
        self.assertEqual(self.client.post(reverse("accept_recommendation", args=[self.task.pk]), values).status_code, 409)
        self.assertFalse(self.task.gate_decisions.exists())


class StorageTests(TestCase):
    def test_creates_ignore_without_changing_existing_records(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            work = project / ".ai-work"
            work.mkdir()
            record = work / "existing.md"
            record.write_text("existing", encoding="utf-8")
            prepare_storage(project)
            prepare_storage(project)
            self.assertEqual((project / ".flamethrower" / ".gitignore").read_text(), "*\n")
            self.assertEqual(record.read_text(), "existing")

    def test_refuses_to_overwrite_an_existing_ignore_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            storage = project / ".flamethrower"
            storage.mkdir()
            ignore = storage / ".gitignore"
            ignore.write_text("keep this\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                prepare_storage(project)
            self.assertEqual(ignore.read_text(), "keep this\n")

    def test_refuses_symlinked_storage(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / "project"
            project.mkdir()
            (project / ".flamethrower").symlink_to(Path(temporary), target_is_directory=True)
            with self.assertRaises(ValueError):
                prepare_storage(project)
