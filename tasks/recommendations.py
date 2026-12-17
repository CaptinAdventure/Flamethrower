import json
import re

_BLOCK = re.compile(
    r"(?<![A-Za-z0-9_])FLAMETHROWER_GATE_RECOMMENDATION\s*(?=\{)"
    r"(.*?)\s*(?:END_FLAMETHROWER_GATE_RECOMMENDATION)?\s*\Z",
    re.DOTALL,
)
_ARCHITECT_BLOCK = re.compile(
    r"(?:\A|\n)FLAMETHROWER_ARCHITECT_PLAN\r?\n(.*?)\r?\nEND_FLAMETHROWER_ARCHITECT_PLAN\s*\Z",
    re.DOTALL,
)
_ARCHITECT_JSON_MARKER = "FLAMETHROWER_ARCHITECT_PLAN_JSON"
_ARCHITECT_JSON_START = re.compile(rf"(?<!END_){_ARCHITECT_JSON_MARKER}")
_ARCHITECT_JSON_END = re.compile(rf"END_{_ARCHITECT_JSON_MARKER}")
# Agents sometimes wrap the JSON in a Markdown fence despite instructions.
_FENCE = re.compile(r"\A```[a-zA-Z]*\s*|\s*```\Z")
_PROJECT_BLOCK = re.compile(
    r"(?:\A|\n)FLAMETHROWER_PROJECT_ANSWER\r?\n(.*?)\r?\nEND_FLAMETHROWER_PROJECT_ANSWER\s*\Z",
    re.DOTALL,
)
_CHAT_BLOCK = re.compile(
    r"(?:\A|\n)FLAMETHROWER_CHAT_ANSWER\r?\n(.*?)\r?\nEND_FLAMETHROWER_CHAT_ANSWER\s*\Z",
    re.DOTALL,
)
_QUESTION_BLOCK = re.compile(
    r"(?:\A|\n)FLAMETHROWER_QUESTION\r?\n(.*?)\r?\nEND_FLAMETHROWER_QUESTION\s*\Z",
    re.DOTALL,
)
_DEVELOPER_COMPLETE = "FLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE"
_NO_WORK_BLOCK = re.compile(
    r"\s*FLAMETHROWER_NO_WORK\r?\n(.*?)\r?\nEND_FLAMETHROWER_NO_WORK\s*",
    re.DOTALL,
)


def unique_marker_lines(text, start, end):
    lines = text.splitlines()
    return lines.count(start) == 1 and lines.count(end) == 1


def question_text(text):
    match = _QUESTION_BLOCK.search(text)
    if not match or not unique_marker_lines(text, "FLAMETHROWER_QUESTION", "END_FLAMETHROWER_QUESTION"):
        return ""
    return match.group(1).strip()


def developer_complete(text):
    normalized = text.replace("\r\n", "\n").strip()
    return (
            normalized.endswith(_DEVELOPER_COMPLETE)
            and unique_marker_lines(normalized, "FLAMETHROWER_DEVELOPER_COMPLETE", "END_FLAMETHROWER_DEVELOPER_COMPLETE")
            and (normalized == _DEVELOPER_COMPLETE or normalized[-len(_DEVELOPER_COMPLETE) - 1] == "\n")
    )


def parse_no_work(text):
    start, end = "FLAMETHROWER_NO_WORK", "END_FLAMETHROWER_NO_WORK"
    if start not in text.splitlines() and end not in text.splitlines():
        return None, ""
    match = _NO_WORK_BLOCK.fullmatch(text)
    if not match or not unique_marker_lines(text, start, end):
        return None, "Use only one no-work block, with no plan, question, or other text outside it."
    try:
        data = json.loads(match.group(1))
    except (ValueError, RecursionError):
        return None, "No-work report must contain valid JSON."
    if not isinstance(data, dict) or set(data) != {"reason", "evidence"} or not all(
            isinstance(value, str) and value.strip() and len(value) <= 20000 for value in data.values()
    ):
        return None, "No-work report needs only reason and evidence, each a non-empty string of at most 20000 characters."
    return {key: value.strip() for key, value in data.items()}, ""


def architect_plan(text):
    proposal = structured_architect_plan(text)
    if proposal:
        return format_architect_plan(proposal)
    match = _ARCHITECT_BLOCK.search(text)
    if (
            not match or not unique_marker_lines(text, "FLAMETHROWER_ARCHITECT_PLAN", "END_FLAMETHROWER_ARCHITECT_PLAN")
    ):
        return ""
    return match.group(1).strip()


def structured_architect_plan(text):
    return parse_architect_plan(text)[0]


def parse_architect_plan(text):
    """Return (plan, error); error is "" when the text has no JSON plan block."""
    starts = list(_ARCHITECT_JSON_START.finditer(text))
    ends = list(_ARCHITECT_JSON_END.finditer(text))
    if not starts and not ends:
        return None, ""
    if len(starts) != 1 or len(ends) != 1:
        return None, (
            f"Use exactly one {_ARCHITECT_JSON_MARKER} block; found {len(starts)} start and {len(ends)} end markers."
        )
    start, end = starts[0], ends[0]
    if end.start() < start.end():
        return None, f"END_{_ARCHITECT_JSON_MARKER} appears before {_ARCHITECT_JSON_MARKER}."
    if text[end.end():].strip():
        return None, f"Put nothing after END_{_ARCHITECT_JSON_MARKER}; the block must end the response."
    body = _FENCE.sub("", text[start.end():end.start()].strip()).strip()
    if not body:
        return None, "The plan block is empty."
    try:
        data = json.loads(body)
    except json.JSONDecodeError as error:
        return None, f"The plan block is not valid JSON: {error.msg} at line {error.lineno}, column {error.colno}."
    except (ValueError, RecursionError):
        return None, "The plan block is not valid JSON."
    error = _architect_schema_error(data)
    return (None, error) if error else (data, "")


def _architect_schema_error(data):
    sections = ("affected_components", "dependencies", "risks", "permissions", "verification", "alternatives")
    if not isinstance(data, dict):
        return "The plan JSON must be an object."
    expected = {"summary", "design", "diagrams", "unverified", *sections}
    missing, extra = sorted(expected - set(data)), sorted(set(data) - expected)
    if missing or extra:
        return "; ".join(filter(None, (
            missing and "Missing fields: " + ", ".join(missing),
            extra and "Unexpected fields: " + ", ".join(extra),
        ))) + "."

    def valid_text(value, limit=20000):
        return isinstance(value, str) and bool(value.strip()) and len(value) <= limit

    for key in ("summary", "design"):
        if not valid_text(data[key]):
            return f"{key} must be a non-empty string of at most 20000 characters."
    for key in sections:
        if not isinstance(data[key], list) or len(data[key]) > 20 or not all(valid_text(item) for item in data[key]):
            return f"{key} must be an array of at most 20 non-empty strings."
    if not isinstance(data["diagrams"], list) or len(data["diagrams"]) > 2 or not all(valid_text(item) for item in data["diagrams"]):
        return "diagrams must be an array of at most two non-empty Mermaid sources."
    if not isinstance(data["unverified"], list) or len(data["unverified"]) > 20:
        return "unverified must be an array of at most 20 objects."
    for index, item in enumerate(data["unverified"]):
        if not isinstance(item, dict) or set(item) != {"title", "question", "context"}:
            return f"unverified[{index}] must have exactly the fields title, question, and context."
        if not valid_text(item["title"], 200) or not valid_text(item["question"]) or not valid_text(item["context"]):
            return f"unverified[{index}] needs a title of at most 200 characters and non-empty question and context."
    return ""


def format_architect_plan(data):
    sections = (
        ("Affected components", "affected_components"), ("Dependencies", "dependencies"),
        ("Risks", "risks"), ("Permissions", "permissions"), ("Verification", "verification"),
        ("Alternatives", "alternatives"),
    )
    parts = [f"## Summary\n\n{data['summary']}", f"## Design\n\n{data['design']}"]
    for heading, key in sections:
        contents = "\n".join(f"- {item}" for item in data[key]) or "None reported."
        parts.append(f"## {heading}\n\n{contents}")
    if data["diagrams"]:
        parts.append("## Diagrams\n\n" + "\n\n".join(f"```mermaid\n{diagram}\n```" for diagram in data["diagrams"]))
    if data["unverified"]:
        parts.append("## Unverified checks\n\n" + "\n".join(
            f"- **{item['title']}**: {item['question']} — {item['context']}" for item in data["unverified"]
        ))
    return "\n\n".join(parts)


def project_answer(text):
    match = _PROJECT_BLOCK.search(text)
    if not match or not unique_marker_lines(text, "FLAMETHROWER_PROJECT_ANSWER", "END_FLAMETHROWER_PROJECT_ANSWER"):
        return ""
    return match.group(1).strip()


def chat_answer(text):
    match = _CHAT_BLOCK.search(text)
    if not match or not unique_marker_lines(text, "FLAMETHROWER_CHAT_ANSWER", "END_FLAMETHROWER_CHAT_ANSWER"):
        return ""
    return match.group(1).strip()


def final_agent_report(events):
    chunks = []
    for event in reversed(events):
        if event.kind in ("thought", "thought content"):
            continue
        if event.kind != "message":
            break
        chunks.append(event.content)
    text = "".join(reversed(chunks)).strip()
    match = _BLOCK.search(text)
    recommendation = None
    work_summary = None
    narrative = ""
    if match and not any(
            line in ("FLAMETHROWER_GATE_RECOMMENDATION", "END_FLAMETHROWER_GATE_RECOMMENDATION")
            for line in text[:match.start()].splitlines()
    ):
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            fields = ("result", "recommendation", "summary", "evidence", "untested", "reason")
            if all(isinstance(data.get(key), str) and data[key].strip() for key in fields):
                allowed = {
                    "passed": ("advance", "hold"),
                    "failed": ("rework", "hold"),
                    "unverified": ("rework", "hold"),
                }
                if data["recommendation"] in allowed.get(data["result"], ()):
                    recommendation = {key: data[key].strip() for key in fields}
                    narrative = text[:match.start()].strip()
            work_summary = parse_work_summary(data.get("work_summary"))
    return {"text": text, "recommendation": recommendation, "work_summary": work_summary, "narrative": narrative}


def parse_work_summary(data):
    def valid_text(value):
        return isinstance(value, str) and bool(value.strip()) and len(value) <= 2000

    if not isinstance(data, dict) or set(data) != {"overview", "highlights", "limitations"}:
        return None
    highlights = data["highlights"]
    if (
            not valid_text(data["overview"]) or not valid_text(data["limitations"])
            or not isinstance(highlights, list) or len(highlights) > 6
    ):
        return None
    fields = ("title", "detail", "evidence", "how_to_see")
    if not all(
            isinstance(item, dict) and set(item) == set(fields) and all(valid_text(item[key]) for key in fields)
            for item in highlights
    ):
        return None
    return {
        "overview": data["overview"].strip(),
        "highlights": [{key: item[key].strip() for key in fields} for item in highlights],
        "limitations": data["limitations"].strip(),
    }


def recommendation_evidence(run, recommendation):
    return (
        f"Agent recommendation from {run.get_stage_display()} run #{run.pk} (not independently verified):\n"
        f"Summary: {recommendation['summary']}\n"
        f"Evidence: {recommendation['evidence']}\n"
        f"Untested: {recommendation['untested']}\n"
        f"Reason: {recommendation['reason']}"
    )
