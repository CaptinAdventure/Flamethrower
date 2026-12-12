import asyncio
from acp.exceptions import RequestError
from acp.schema import SessionConfigSelectGroup
from asgiref.sync import sync_to_async
from django.utils import timezone

from .models import AcpEndpoint, AgentRun, RunEvent


def session_models(session):
    options = [
        option for option in session.config_options or ()
        if option.type == "select" and option.category == "model"
    ]
    if not options:
        options = [
            option for option in session.config_options or ()
            if option.type == "select" and option.id == "model"
        ]
    if not options:
        return [], None
    if len(options) != 1:
        raise ValueError("The worker advertised multiple model selectors.")
    selector = options[0]
    models = []
    seen = set()
    for entry in selector.options:
        for option in entry.options if isinstance(entry, SessionConfigSelectGroup) else (entry,):
            if not option.value or len(option.value) > 512 or not option.name or len(option.name) > 512:
                raise ValueError("The worker advertised an invalid model ID or name.")
            if option.value in seen:
                continue
            seen.add(option.value)
            models.append({"id": option.value, "name": option.name})
            if len(models) > 1000:
                raise ValueError("The worker advertised too many models.")
    return models, selector


def cache_endpoint_models(endpoint, models):
    AcpEndpoint.objects.filter(pk=endpoint.pk, worker_id=endpoint.worker_id).update(
        available_models=models, models_checked_at=timezone.now(),
    )


async def configure_run_model(connection, session, run_id, endpoint):
    async def record(kind, text):
        await sync_to_async(RunEvent.objects.create, thread_sensitive=True)(
            run_id=run_id, kind=kind, content=text,
        )

    try:
        models, selector = session_models(session)
    except ValueError as error:
        await record("warning", f"Could not discover worker models: {error} Keeping the session's current/default model.")
        return
    await sync_to_async(cache_endpoint_models, thread_sensitive=True)(endpoint, models)
    model_id = await sync_to_async(
        lambda: AgentRun.objects.values_list("model_id", flat=True).get(pk=run_id), thread_sensitive=True,
    )()
    if not model_id:
        return
    try:
        if selector is None or model_id not in {model["id"] for model in models}:
            raise ValueError("The requested model is not advertised by this session.")
        if selector.current_value != model_id:
            result = await asyncio.wait_for(connection.set_config_option(
                config_id=selector.id, session_id=session.session_id, value=model_id,
            ), timeout=15)
            _, applied = session_models(result)
            if applied is None or applied.current_value != model_id:
                raise ValueError("The worker did not confirm the requested model.")
    except (RequestError, asyncio.TimeoutError, ValueError) as error:
        reason = str(error) or type(error).__name__
        await record(
            "warning", f"Requested model {model_id!r} could not be applied: {reason} "
                       "Continuing with the session's current/default model; the run was not restarted.",
        )
    else:
        await record("status", f"Using requested model: {model_id}")
