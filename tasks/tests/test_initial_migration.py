import os
from pathlib import Path
import subprocess
import sys
import tempfile

from django.test import SimpleTestCase, TestCase

from ..models import AcpEndpoint, LinkType, RepositorySettings


class WorkTypeRemovalMigrationTests(SimpleTestCase):
    def test_existing_tasks_runs_and_links_survive_removal(self):
        script = """
import django
django.setup()
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

old = ('tasks', '0035_agentquestion_completion_override')
new = ('tasks', '0036_remove_work_types')
executor = MigrationExecutor(connection)
executor.migrate([old])
apps = executor.loader.project_state([old]).apps
Task = apps.get_model('tasks', 'Task')
WorkType = apps.get_model('tasks', 'WorkType')
Run = apps.get_model('tasks', 'AgentRun')
Link = apps.get_model('tasks', 'TaskLink')
LinkType = apps.get_model('tasks', 'LinkType')
work_type = WorkType.objects.get(title='Bug')
first = Task.objects.create(title='Existing task', request='Keep this', work_type=work_type, severity='critical')
second = Task.objects.create(title='Other', request='Keep this too', work_type=work_type)
Link.objects.create(source=first, target=second, link_type=LinkType.objects.get(name='Relates'))
Run.objects.create(task=first, task_version=first.version, request_snapshot='Keep this', plan_snapshot='')
executor = MigrationExecutor(connection)
executor.migrate([new])
apps = executor.loader.project_state([new]).apps
Task = apps.get_model('tasks', 'Task')
assert Task.objects.get(pk=first.pk).severity == 'critical'
assert Task.objects.get(pk=first.pk).request == 'Keep this'
assert apps.get_model('tasks', 'TaskLink').objects.filter(source_id=first.pk, target_id=second.pk).exists()
assert apps.get_model('tasks', 'AgentRun').objects.filter(task_id=first.pk).exists()
assert 'tasks_worktype' not in connection.introspection.table_names()
"""
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / ".flamethrower").mkdir()
            env = {**os.environ, "DJANGO_SETTINGS_MODULE": "flamethrower.settings", "FLAMETHROWER_PROJECT": directory}
            result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_brave_mode_migrates_only_active_runs(self):
        script = """
import django
django.setup()
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

old = ('tasks', '0036_remove_work_types')
new = ('tasks', '0037_run_brave_mode')
executor = MigrationExecutor(connection)
executor.migrate([old])
apps = executor.loader.project_state([old]).apps
Task = apps.get_model('tasks', 'Task')
Run = apps.get_model('tasks', 'AgentRun')
task = Task.objects.create(title='Existing task', request='r', brave_mode=True)
active = Run.objects.create(task=task, task_version=0, status='waiting')
done = Run.objects.create(task=task, task_version=0, status='completed')
cancelled = Run.objects.create(task=task, task_version=0, status='running', cancel_requested=True)
project = Run.objects.create(stage='project', task_version=0, status='running')
executor = MigrationExecutor(connection)
executor.migrate([new])
Run = executor.loader.project_state([new]).apps.get_model('tasks', 'AgentRun')
assert Run.objects.get(pk=active.pk).brave_mode
assert not Run.objects.get(pk=done.pk).brave_mode
assert not Run.objects.get(pk=cancelled.pk).brave_mode
assert not Run.objects.get(pk=project.pk).brave_mode
"""
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / ".flamethrower").mkdir()
            env = {**os.environ, "DJANGO_SETTINGS_MODULE": "flamethrower.settings", "FLAMETHROWER_PROJECT": directory}
            result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_task_brave_mode_migrates_active_runs_and_child_inheritance(self):
        script = """
import django
django.setup()
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

old = ('tasks', '0040_epic_brave_mode_inheritance')
new = ('tasks', '0041_task_brave_mode')
executor = MigrationExecutor(connection)
executor.migrate([old])
apps = executor.loader.project_state([old]).apps
Task = apps.get_model('tasks', 'Task')
Run = apps.get_model('tasks', 'AgentRun')
epic = Task.objects.create(title='Epic', request='r', kind='epic', inherit_brave_mode_to_children=True)
idle = Task.objects.create(title='Idle child', request='r', parent=epic)
active_off = Task.objects.create(title='Active child', request='r', parent=epic)
Run.objects.create(task=active_off, task_version=0, status='running', brave_mode=False)
grandchild = Task.objects.create(title='Grandchild', request='r', parent=active_off)
independent = Task.objects.create(title='Independent', request='r')
Run.objects.create(task=independent, task_version=0, status='waiting', brave_mode=True)
executor = MigrationExecutor(connection)
executor.migrate([new])
Task = executor.loader.project_state([new]).apps.get_model('tasks', 'Task')
assert Task.objects.get(pk=epic.pk).brave_mode
assert Task.objects.get(pk=idle.pk).brave_mode
assert not Task.objects.get(pk=active_off.pk).brave_mode
assert not Task.objects.get(pk=grandchild.pk).brave_mode
assert Task.objects.get(pk=independent.pk).brave_mode
"""
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / ".flamethrower").mkdir()
            env = {**os.environ, "DJANGO_SETTINGS_MODULE": "flamethrower.settings", "FLAMETHROWER_PROJECT": directory}
            result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)


class InitialDataTests(TestCase):
    def test_default_settings_are_available(self):
        self.assertEqual(LinkType.objects.count(), 4)
        self.assertTrue(RepositorySettings.objects.filter(pk=1).exists())
        self.assertIn({"server": "flamethrower", "tool": None}, RepositorySettings.objects.get(pk=1).allowed_mcp_tools)

    def test_new_database_has_no_preconfigured_endpoint(self):
        self.assertFalse(AcpEndpoint.objects.exists())

    def test_default_rule_migration_preserves_other_rules_and_is_idempotent(self):
        from importlib import import_module
        from types import SimpleNamespace

        from django.apps import apps
        from django.db import connection

        settings = RepositorySettings.objects.get(pk=1)
        settings.allowed_mcp_tools = [{"server": "Other", "tool": "read"}]
        settings.save(update_fields=["allowed_mcp_tools"])
        migrate = import_module("tasks.migrations.0019_alter_repositorysettings_allowed_mcp_tools").add_flamethrower_rule
        migrate(apps, SimpleNamespace(connection=connection))
        migrate(apps, SimpleNamespace(connection=connection))
        settings.refresh_from_db()
        self.assertEqual(settings.allowed_mcp_tools, [
            {"server": "Other", "tool": "read"}, {"server": "flamethrower", "tool": None},
        ])
