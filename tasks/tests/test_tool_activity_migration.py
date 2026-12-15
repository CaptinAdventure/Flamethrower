import os
from pathlib import Path
import subprocess
import sys
import tempfile

from django.test import SimpleTestCase


class ToolActivityMigrationTests(SimpleTestCase):
    def run_migration_script(self, script):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / ".flamethrower").mkdir()
            env = {
                **os.environ,
                "DJANGO_SETTINGS_MODULE": "flamethrower.settings",
                "FLAMETHROWER_PROJECT": directory,
            }
            return subprocess.run(
                [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60,
            )

    def test_historical_tool_and_permission_records_are_sanitized_without_reordering(self):
        script = """
import django
django.setup()
import json
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

old = ('tasks', '0041_task_brave_mode')
new = ('tasks', '0042_sanitize_tool_activity')
executor = MigrationExecutor(connection)
executor.migrate([old])
apps = executor.loader.project_state([old]).apps
Task = apps.get_model('tasks', 'Task')
Run = apps.get_model('tasks', 'AgentRun')
Permission = apps.get_model('tasks', 'PermissionRequest')
Event = apps.get_model('tasks', 'RunEvent')
task = Task.objects.create(title='Historical', request='r')
run = Run.objects.create(task=task, task_version=0, status='completed')
Permission.objects.create(run=run, tool_call={
    'toolCallId': 'permission-1', 'kind': 'execute', 'title': 'Run command',
    'rawInput': {'command': 'echo retained'}, 'status': 'completed',
    'rawOutput': {'stdout': 'SECRET_PERMISSION_OUTPUT'},
    'content': [{'type': 'text', 'text': 'SECRET_PERMISSION_CONTENT'}],
    'locations': [{'path': 'retained.py', 'content': 'SECRET_LOCATION_CONTENT'}],
    'originToolCall': {'kind': 'execute', 'rawInput': {'command': 'echo retained'},
                       'rawOutput': 'SECRET_ORIGIN_OUTPUT'},
}, options=[{'optionId': 'allow', 'kind': 'allow_once'}])
Permission.objects.create(run=run, tool_call=['SECRET_MALFORMED_PERMISSION'], options=[])
first = Event.objects.create(run=run, kind='message', content='before')
tool = Event.objects.create(run=run, kind='tool', content=json.dumps({
    'sessionUpdate': 'tool_call_update', 'toolCallId': 'call-1', 'kind': 'execute',
    'title': 'Run command', 'rawInput': {'command': 'echo retained'}, 'status': 'failed',
    'rawOutput': {'stderr': 'SECRET_TOOL_OUTPUT'},
    'content': [{'type': 'text', 'text': 'SECRET_TOOL_CONTENT'}],
    'locations': [{'path': 'retained.py', 'content': 'SECRET_LOCATION_CONTENT'}],
}))
malformed = Event.objects.create(run=run, kind='tool', content='SECRET_MALFORMED_TOOL')
decision = Event.objects.create(run=run, kind='permission decision', content=json.dumps({
    'toolCall': {'toolCallId': 'call-1', 'kind': 'execute',
                 'rawInput': {'command': 'echo retained'}, 'rawOutput': 'SECRET_DECISION_OUTPUT',
                 'content': [{'text': 'SECRET_DECISION_CONTENT'}]},
    'selectedOption': {'optionId': 'allow', 'name': 'Allow once',
                       'content': 'SECRET_OPTION_CONTENT'},
    'automatic': False, 'reason': 'User approved.',
    'rawOutput': 'SECRET_DECISION_FIELD',
}))
bad_decision = Event.objects.create(run=run, kind='permission decision', content='SECRET_BAD_DECISION')
last = Event.objects.create(run=run, kind='message', content='after')

executor = MigrationExecutor(connection)
executor.migrate([new])
apps = executor.loader.project_state([new]).apps
Permission = apps.get_model('tasks', 'PermissionRequest')
Event = apps.get_model('tasks', 'RunEvent')
permissions = list(Permission.objects.filter(run_id=run.pk).order_by('pk'))
assert permissions[0].tool_call['rawInput'] == {'command': 'echo retained'}
assert permissions[0].tool_call['outcome'] == 'completed'
assert 'rawOutput' not in permissions[0].tool_call
assert 'content' not in permissions[0].tool_call
assert permissions[0].tool_call['locations'] == [{'path': 'retained.py'}]
assert 'rawOutput' not in permissions[0].tool_call['originToolCall']
assert permissions[1].tool_call == {'redacted': True, 'outcome': 'unknown'}

events = list(Event.objects.filter(run_id=run.pk).order_by('pk'))
assert [event.pk for event in events] == [first.pk, tool.pk, malformed.pk, decision.pk, bad_decision.pk, last.pk]
assert Event.objects.get(pk=first.pk).content == 'before'
assert Event.objects.get(pk=last.pk).content == 'after'
safe_tool = json.loads(Event.objects.get(pk=tool.pk).content)
assert safe_tool['toolCallId'] == 'call-1'
assert safe_tool['rawInput'] == {'command': 'echo retained'}
assert safe_tool['status'] == 'failed' and safe_tool['outcome'] == 'failed'
assert all(secret not in Event.objects.get(pk=tool.pk).content for secret in (
    'SECRET_TOOL_OUTPUT', 'SECRET_TOOL_CONTENT', 'SECRET_LOCATION_CONTENT'))
assert json.loads(Event.objects.get(pk=malformed.pk).content) == {
    'redacted': True, 'outcome': 'unknown',
}
safe_decision = json.loads(Event.objects.get(pk=decision.pk).content)
assert safe_decision['selectedOption']['optionId'] == 'allow'
assert safe_decision['toolCall']['rawInput'] == {'command': 'echo retained'}
assert 'rawOutput' not in safe_decision and 'rawOutput' not in safe_decision['toolCall']
assert 'content' not in safe_decision['toolCall']
assert 'content' not in safe_decision['selectedOption']
assert json.loads(Event.objects.get(pk=bad_decision.pk).content) == {
    'redacted': True, 'decision': 'unknown',
}
"""
        result = self.run_migration_script(script)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_migration_refuses_to_clean_while_runs_may_still_write(self):
        script = """
import django
django.setup()
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

old = ('tasks', '0041_task_brave_mode')
new = ('tasks', '0042_sanitize_tool_activity')
executor = MigrationExecutor(connection)
executor.migrate([old])
apps = executor.loader.project_state([old]).apps
Task = apps.get_model('tasks', 'Task')
Run = apps.get_model('tasks', 'AgentRun')
task = Task.objects.create(title='Active', request='r')
Run.objects.create(
    task=task, status='running', task_version=0, request_snapshot='', plan_snapshot='',
)
executor = MigrationExecutor(connection)
try:
    executor.migrate([new])
except RuntimeError as error:
    assert 'Stop agent and worker writers' in str(error)
else:
    raise AssertionError('Migration proceeded while an old writer could still persist raw output')
"""
        result = self.run_migration_script(script)
        self.assertEqual(result.returncode, 0, result.stderr)
