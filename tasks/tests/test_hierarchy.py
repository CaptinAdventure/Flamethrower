from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from ..models import Task


class TaskHierarchyTests(TestCase):
    def test_any_task_can_have_a_parent(self):
        root = Task.objects.create(title="Root", request="Request", kind=Task.Kind.EPIC)
        child = Task.objects.create(title="Child", request="Request", parent=root)
        grandchild = Task(title="Grandchild", request="Request", parent=child)
        grandchild.full_clean()
        grandchild.save()
        self.assertEqual(root.children.get(), child)
        self.assertEqual(grandchild.parent, child)

    def test_clean_rejects_ancestor_cycle(self):
        root = Task.objects.create(title="Root", request="Request")
        child = Task.objects.create(title="Child", request="Request", parent=root)
        root.parent = child
        with self.assertRaises(ValidationError):
            root.full_clean()

    def test_database_rejects_self_parent(self):
        task = Task.objects.create(title="Task", request="Request")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Task.objects.filter(pk=task.pk).update(parent=task)
