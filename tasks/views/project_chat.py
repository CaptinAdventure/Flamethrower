import json

from django.db import OperationalError, connection, transaction
from django.db.models import F
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from ..acp import AcpUnavailable, create_project_run
from ..agent_scheduler import wake_scheduler
from ..db import is_sqlite_busy
from ..models import AgentQuestion, AgentRun, ProjectChatSession, ProjectChatTurn
from ..recommendations import chat_answer, final_agent_report, project_answer

MAX_MESSAGE_LENGTH = 200000
RETENTION_NOTICE = (
    "Deleting hides this chat session, but its run history, conversation content, and task-change audit remain stored. "
    "This is not privacy erasure."
)


def _json_body(request, expected_fields):
    if request.content_type != "application/json":
        raise ValueError("Content-Type must be application/json.")
    if len(request.body) > MAX_MESSAGE_LENGTH + 4096:
        raise ValueError("Request body is too large.")
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ValueError("Invalid JSON.") from error
    if not isinstance(data, dict) or data.keys() - expected_fields:
        raise ValueError(f"Expected a JSON object with only {', '.join(sorted(expected_fields))}.")
    return data


def _session_data(session):
    last_turn = session.turns.select_related("run").order_by("-sequence").first()
    return {
        "id": session.pk,
        "title": session.title,
        "created_at": session.created_at.isoformat(),
        "updated_at": session.updated_at.isoformat(),
        "turn_count": session.turns.count(),
        "last_turn_status": last_turn.run.status if last_turn else None,
    }


def _turn_data(turn):
    messages = list(turn.run.events.filter(kind="message").order_by("id"))
    transcript = [
        (event.created_at, 0, event.pk, {"kind": "message", "content": event.content}) for event in messages
    ]
    for question in turn.run.questions.filter(outcome=AgentQuestion.Outcome.ANSWERED):
        transcript.append((question.created_at, 1, question.pk, {"kind": "question", "content": question.message}))
        transcript.append((question.answered_at or question.created_at, 2, question.pk, {"kind": "answer", "content": question.answer}))
    transcript.sort(key=lambda item: (item[0], item[1], item[2]))
    return {
        "id": turn.pk,
        "sequence": turn.sequence,
        "user_message": turn.user_message,
        "run_id": turn.run_id,
        "status": turn.run.status,
        "error": turn.run.error,
        "created_at": turn.created_at.isoformat(),
        "assistant_messages": [event.content for event in messages],
        "transcript": [item[3] for item in transcript],
    }


def _lock_session(session_id):
    if connection.vendor == "sqlite":
        # SQLite does not implement SELECT FOR UPDATE; this write serializes session mutations.
        ProjectChatSession.objects.filter(pk=session_id).update(id=F("id"))
    return ProjectChatSession.objects.select_for_update().get(pk=session_id)


def _busy_response(error):
    if is_sqlite_busy(error):
        return JsonResponse({"error": "The chat session is busy; retry the request."}, status=409)
    raise error


def _conversation_snapshot(session):
    history = []
    for turn in session.turns.select_related("run").order_by("sequence"):
        run = turn.run
        item = {"user": turn.user_message, "status": run.status}
        questions = run.questions.filter(outcome=AgentQuestion.Outcome.ANSWERED).order_by("created_at", "id")
        item["answered_questions"] = [
            {"question": question.message, "answer": question.answer} for question in questions
        ]
        events = list(run.events.all())
        if run.status == AgentRun.Status.COMPLETED:
            last_message = next((i for i in range(len(events) - 1, -1, -1) if events[i].kind == "message"), None)
            if last_message is not None:
                text = final_agent_report(events[:last_message + 1])["text"]
                legacy = run.project_mode == AgentRun.ProjectMode.INQUIRY
                answer = project_answer(text) if legacy else chat_answer(text)
                if answer:
                    marker = "FLAMETHROWER_PROJECT_ANSWER" if legacy else "FLAMETHROWER_CHAT_ANSWER"
                    prefix = text.split(marker, 1)[0].strip()
                    item["assistant"] = f"{prefix}\n\n{answer}" if prefix else answer
        elif run.status == AgentRun.Status.ACKNOWLEDGED:
            item["unverified_interrupted_output"] = "".join(
                event.content for event in events if event.kind == "message"
            )
        history.append(item)
    return json.dumps(history, ensure_ascii=False)


@require_http_methods(["GET", "POST"])
def project_chat_sessions(request):
    if request.method == "GET":
        sessions = ProjectChatSession.objects.filter(deleted_at__isnull=True)
        return JsonResponse({"sessions": [_session_data(session) for session in sessions]})
    try:
        data = _json_body(request, {"title"})
        title = data.get("title", "New chat")
        if not isinstance(title, str) or not title.strip() or len(title) > 200:
            raise ValueError("title must be a non-empty string of at most 200 characters.")
    except ValueError as error:
        return JsonResponse({"error": str(error)}, status=400)
    session = ProjectChatSession.objects.create(title=title.strip())
    return JsonResponse({"session": _session_data(session)}, status=201)


@require_http_methods(["GET", "DELETE"])
def project_chat_session(request, session_id):
    if request.method == "GET":
        session = ProjectChatSession.objects.filter(pk=session_id, deleted_at__isnull=True).first()
        if session is None:
            return JsonResponse({"error": "Chat session not found."}, status=404)
        return JsonResponse({
            "session": _session_data(session),
            "turns": [_turn_data(turn) for turn in session.turns.select_related("run").all()],
        })
    try:
        data = _json_body(request, {"confirm_retention"})
        if data.get("confirm_retention") is not True:
            return JsonResponse({
                "error": "Confirmation required before deleting retained chat history.",
                "retention_notice": RETENTION_NOTICE,
            }, status=409)
        with transaction.atomic():
            session = _lock_session(session_id)
            if session.deleted_at is not None:
                return JsonResponse({"error": "This chat session was already deleted."}, status=404)
            if session.turns.filter(run__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists():
                return JsonResponse({
                    "error": "Finish active turns and acknowledge interrupted turns before deleting this session."
                }, status=409)
            session.deleted_at = timezone.now()
            session.save(update_fields=["deleted_at", "updated_at"])
    except ProjectChatSession.DoesNotExist:
        return JsonResponse({"error": "Chat session not found."}, status=404)
    except ValueError as error:
        return JsonResponse({"error": str(error)}, status=400)
    except OperationalError as error:
        return _busy_response(error)
    return JsonResponse({"deleted": True, "retention_notice": RETENTION_NOTICE})


@require_http_methods(["POST"])
def project_chat_turns(request, session_id):
    idempotency_key = request.headers.get("Idempotency-Key", "")
    if not idempotency_key or len(idempotency_key) > 128:
        return JsonResponse({"error": "Provide an Idempotency-Key of 1 to 128 characters."}, status=400)
    try:
        data = _json_body(request, {"message"})
        message = data.get("message")
        if not isinstance(message, str) or not message.strip() or len(message) > MAX_MESSAGE_LENGTH:
            raise ValueError(f"message must be a non-empty string of at most {MAX_MESSAGE_LENGTH} characters.")
        try:
            message.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ValueError("message must contain valid Unicode.") from error
        with transaction.atomic():
            session = _lock_session(session_id)
            if session.deleted_at is not None:
                return JsonResponse({"error": "Chat session not found."}, status=404)
            existing = session.turns.select_related("run").filter(idempotency_key=idempotency_key).first()
            if existing is not None:
                if existing.user_message != message:
                    return JsonResponse({
                        "error": "This Idempotency-Key was already used with a different message."
                    }, status=409)
                return JsonResponse({"turn": _turn_data(existing), "replayed": True})
            if session.turns.filter(run__status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists():
                return JsonResponse({
                    "error": "Finish the active turn or inspect and acknowledge the interrupted turn before continuing."
                }, status=409)
            run = create_project_run(
                message, mode=AgentRun.ProjectMode.CHAT, context_snapshot=_conversation_snapshot(session),
            )
            turn = ProjectChatTurn.objects.create(
                session=session,
                run=run,
                sequence=(session.turns.order_by("-sequence").values_list("sequence", flat=True).first() or 0) + 1,
                user_message=message,
                idempotency_key=idempotency_key,
            )
            ProjectChatSession.objects.filter(pk=session.pk).update(updated_at=timezone.now())
            transaction.on_commit(wake_scheduler)
    except ProjectChatSession.DoesNotExist:
        return JsonResponse({"error": "Chat session not found."}, status=404)
    except AcpUnavailable as error:
        return JsonResponse({"error": str(error)}, status=503)
    except ValueError as error:
        return JsonResponse({"error": str(error)}, status=400)
    except OperationalError as error:
        return _busy_response(error)
    return JsonResponse({"turn": _turn_data(turn), "replayed": False}, status=201)
