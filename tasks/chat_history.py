import json

from .models import AgentQuestion, AgentRun
from .recommendations import chat_answer, final_agent_report, project_answer

RECENT_TURNS = 6
MAX_HISTORY_BYTES = 16000


def turn_history(turn, *, include_intermediate=False):
    run = turn.run
    item = {
        "sequence": turn.sequence, "run_id": run.pk, "user": turn.user_message, "status": run.status,
    }
    questions = [
        {"question": question.message, "answer": question.answer}
        for question in run.questions.filter(outcome=AgentQuestion.Outcome.ANSWERED).order_by("created_at", "id")
    ]
    if questions:
        item["answered_questions"] = questions
    events = list(run.events.all())
    if run.status == AgentRun.Status.COMPLETED:
        if include_intermediate:
            item["assistant"] = "".join(event.content for event in events if event.kind == "message")
            return item
        last_message = next((i for i in range(len(events) - 1, -1, -1) if events[i].kind == "message"), None)
        if last_message is not None:
            text = final_agent_report(events[:last_message + 1])["text"]
            legacy = run.project_mode == AgentRun.ProjectMode.INQUIRY
            answer = project_answer(text) if legacy else chat_answer(text)
            if answer:
                marker = "FLAMETHROWER_PROJECT_ANSWER" if legacy else "FLAMETHROWER_CHAT_ANSWER"
                prefix = text.split(marker, 1)[0].strip()
                item["assistant"] = f"{prefix}\n\n{answer}" if prefix and prefix != answer else answer
    elif run.status == AgentRun.Status.ACKNOWLEDGED:
        item["unverified_interrupted_output"] = "".join(
            event.content for event in events if event.kind == "message"
        )
    return item


def conversation_snapshot(session):
    total = session.turns.count()
    history = {"turn_count": total, "omitted_turns": total, "recent_turns": []}
    for turn in session.turns.select_related("run").order_by("-sequence")[:RECENT_TURNS]:
        candidate = {
            "turn_count": total,
            "omitted_turns": total - len(history["recent_turns"]) - 1,
            "recent_turns": [turn_history(turn), *history["recent_turns"]],
        }
        if len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) > MAX_HISTORY_BYTES:
            break
        history = candidate
    return json.dumps(history, ensure_ascii=False)
