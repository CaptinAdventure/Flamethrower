from django.db import connection


def default_work_type_id():
    # Kept for historical migrations that created tasks before work types were removed.
    # The initial migration seeds "Task" fifth; its schema may be built on a
    # different database while the default database is already migrated.
    if "tasks_worktype" not in connection.introspection.table_names():
        return 5
    with connection.cursor() as cursor:
        cursor.execute("SELECT id FROM tasks_worktype WHERE is_default = %s", [True])
        row = cursor.fetchone()
    if row is None:
        raise RuntimeError("The historical default work type is missing.")
    return row[0]
