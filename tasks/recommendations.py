import json
import re


_BLOCK = re.compile(
    r"(?:\A|\n)FLAMETHROWER_GATE_RECOMMENDATION\r?\n(.*?)\r?\nEND_FLAMETHROWER_GATE_RECOMMENDATION\s*\Z",
    re.DOTALL,
)
_ARCHITECT_BLOCK = re.compile(
    r"(?:\A|\n)FLAMETHROWER_ARCHITECT_PLAN\r?\n(.*?)\r?\nEND_FLAMETHROWER_ARCHITECT_PLAN\s*\Z",
    re.DOTALL,
)
_ARCHITECT_JSON_BLOCK = re.compile(
    r"(?:\A|\n)FLAMETHROWER_ARCHITECT_PLAN_JSON\r?\n(.*?)\r?\nEND_FLAMETHROWER_ARCHITECT_PLAN_JSON\s*\Z",
    re.DOTALL,
)
_PROJECT_BLOCK = re.compile(
    r"(?:\A|\n)FLAMETHROWER_PROJECT_ANSWER\r?\n(.*?)\r?\nEND_FLAMETHROWER_PROJECT_ANSWER\s*\Z",
    re.DOTALL,
)
_QUESTION_BLOCK = re.compile(
    r"(?:\A|\n)FLAMETHROWER_QUESTION\r?\n(.*?)\r?\nEND_FLAMETHROWER_QUESTION\s*\Z",
    re.DOTALL,
)
_DEVELOPER_COMPLETE = "FLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE"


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
    match = _ARCHITECT_JSON_BLOCK.search(text)
    if not match or not unique_marker_lines(text, "FLAMETHROWER_ARCHITECT_PLAN_JSON", "END_FLAMETHROWER_ARCHITECT_PLAN_JSON"):
        return None
    try:
        data = json.loads(match.group(1))
    except (ValueError, RecursionError):
        return None
    sections = ("affected_components", "dependencies", "risks", "permissions", "verification", "alternatives")
    if not isinstance(data, dict) or set(data) != {"summary", "design", "diagrams", "unverified", *sections}:
        return None
    def valid_text(value, limit=20000):
        return isinstance(value, str) and bool(value.strip()) and len(value) <= limit
    if not all(valid_text(data[key]) for key in ("summary", "design")):
        return None
    if any(not isinstance(data[key], list) or len(data[key]) > 20 or not all(valid_text(item) for item in data[key]) for key in sections):
        return None
    if not isinstance(data["diagrams"], list) or len(data["diagrams"]) != 2 or not all(valid_text(item) for item in data["diagrams"]):
        return None
    if not isinstance(data["unverified"], list) or len(data["unverified"]) > 20:
        return None
    for item in data["unverified"]:
        if not isinstance(item, dict) or set(item) != {"title", "question", "context"}:
            return None
        if not valid_text(item["title"], 200) or not valid_text(item["question"]) or not valid_text(item["context"]):
            return None
    return data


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
    if match and unique_marker_lines(text, "FLAMETHROWER_GATE_RECOMMENDATION", "END_FLAMETHROWER_GATE_RECOMMENDATION"):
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
    return {"text": text, "recommendation": recommendation}


def recommendation_evidence(run, recommendation):
    return (
        f"Agent recommendation from {run.get_stage_display()} run #{run.pk} (not independently verified):\n"
        f"Summary: {recommendation['summary']}\n"
        f"Evidence: {recommendation['evidence']}\n"
        f"Untested: {recommendation['untested']}\n"
        f"Reason: {recommendation['reason']}"
    )
