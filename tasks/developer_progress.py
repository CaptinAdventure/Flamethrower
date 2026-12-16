import json
import re
from bisect import bisect_left
from itertools import groupby

from django.db.models import Case, F, TextField, Value, When

from .models import RunEvent, Task


START = "FLAMETHROWER_DEVELOPER_PROGRESS"
END = "END_FLAMETHROWER_DEVELOPER_PROGRESS"
MARKERS = re.compile(rf"{END}|{START}")


def _invalid_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def parse_progress(text):
    """Return the last valid report and the position after its terminating newline."""
    latest = None
    markers = list(MARKERS.finditer(text))
    for index, marker in enumerate(markers):
        if marker.group() != START:
            continue
        before = marker.start()
        if not (before == 0 or text[before - 1] == "\n"):
            continue
        if not (text[marker.end():marker.end() + 1] == "\n"
                or text[marker.end():marker.end() + 2] == "\r\n"):
            continue
        for closing in markers[index + 1:]:
            if closing.group() != END:
                continue
            if text[closing.start() - 1:closing.start()] != "\n":
                continue
            after = closing.end()
            if not (text[after:after + 1] == "\n" or text[after:after + 2] == "\r\n"):
                continue
            try:
                report = json.loads(text[marker.end():closing.start()], parse_constant=_invalid_constant)
            except (ValueError, RecursionError):
                continue
            if isinstance(report, dict):
                percent = report.get("percent")
                step = report.get("step")
                if (type(percent) is int and 0 <= percent <= 100
                        and isinstance(step, str) and 0 < len(step.strip()) <= 200
                        and not any("\ud800" <= char <= "\udfff" for char in step)):
                    newline_length = 2 if text[after:after + 2] == "\r\n" else 1
                    latest = ({"percent": percent, "step": step.strip()}, after + newline_length)
                    break
    return latest


def developer_progress(tasks):
    """Read current-cycle developer reports for tasks in one query."""
    ids = [task.pk for task in tasks if task.stage == Task.Stage.DEVELOPER]
    if not ids:
        return {}
    events = RunEvent.objects.filter(
        run__task_id__in=ids, run__stage=Task.Stage.DEVELOPER,
        run__task_version=F("run__task__version"), run__work_cycle=F("run__task__work_cycle"),
    ).annotate(progress_content=Case(
        When(kind="message", then=F("content")), default=Value(""), output_field=TextField(),
    )).order_by("run_id", "id").values_list("run_id", "run__task_id", "id", "kind", "progress_content")
    latest = {}
    for _, run_events in groupby(events, key=lambda event: event[0]):
        chunks, ends, event_ids = [], [], []
        segment_chunks, segment_ends, segment_ids = [], [], []

        def record(parts, offsets, ids, *, closed=False):
            if not parts:
                return
            text = "".join(parts)
            parsed = parse_progress(text + ("\n" if closed and not text.endswith("\n") else ""))
            if parsed:
                report, position = parsed
                event_id = ids[min(bisect_left(offsets, position), len(ids) - 1)]
                if task_id not in latest or event_id > latest[task_id][0]:
                    latest[task_id] = (event_id, report)

        for _, task_id, event_id, kind, content in run_events:
            if kind != "message":
                record(segment_chunks, segment_ends, segment_ids, closed=True)
                segment_chunks, segment_ends, segment_ids = [], [], []
                continue
            chunks.append(content)
            ends.append((ends[-1] if ends else 0) + len(content))
            event_ids.append(event_id)
            segment_chunks.append(content)
            segment_ends.append((segment_ends[-1] if segment_ends else 0) + len(content))
            segment_ids.append(event_id)
        record(segment_chunks, segment_ends, segment_ids)
        record(chunks, ends, event_ids)
    return {task_id: report for task_id, (_, report) in latest.items()}
