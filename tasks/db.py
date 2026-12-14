import sqlite3
from django.db import connection


def is_sqlite_busy(error):
    code = getattr(error.__cause__, "sqlite_errorcode", None)
    return connection.vendor == "sqlite" and code is not None and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
