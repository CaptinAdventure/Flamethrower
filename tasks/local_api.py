import hashlib
import hmac
import json
import os
import re
from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from pathlib import Path

from flamethrower.api_routes import RESOURCES


def authorized(request):
    token = settings.LOCAL_API_TOKEN
    header = request.headers.get("Authorization", "")
    return (
            request.META.get("REMOTE_ADDR") == "127.0.0.1"
            and bool(token)
            and hmac.compare_digest(header.encode("utf-8"), f"Bearer {token}".encode("utf-8"))
    )


def payload(request):
    if request.content_type != "application/json":
        raise ValueError("Content-Type must be application/json.")
    if len(request.body) > 65536:
        raise ValueError("Request body is too large.")
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ValueError("Invalid JSON.") from error
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object.")
    return data


@require_GET
def discovery(request):
    if request.META.get("REMOTE_ADDR") != "127.0.0.1":
        return JsonResponse({"error": "Unavailable."}, status=401)
    return JsonResponse({
        "authentication": "Bearer token from the project's runtime record; loopback only.",
        "health": {"path": "/api/health/", "methods": ["POST"]},
        "resources": [
            {"name": name, "path": "/api/" + route, "methods": list(methods)}
            for name, route, methods in RESOURCES
        ],
    })


@csrf_exempt
@require_POST
def health(request):
    if request.META.get("REMOTE_ADDR") != "127.0.0.1" or not settings.LOCAL_API_TOKEN:
        return JsonResponse({"error": "Unavailable."}, status=401)
    try:
        data = payload(request)
        challenge = data.get("challenge")
        if set(data) != {"challenge"} or not isinstance(challenge, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}", challenge):
            raise ValueError("Invalid challenge.")
    except ValueError as error:
        return JsonResponse({"error": str(error)}, status=400)
    pid = os.getpid()
    proof = hmac.new(
        settings.LOCAL_API_TOKEN.encode("ascii"), f"{pid}:{challenge}".encode("ascii"), hashlib.sha256,
    ).hexdigest()
    project = os.path.normcase(str(Path(settings.PROJECT_PATH).resolve()))
    project_proof = hmac.new(
        settings.LOCAL_API_TOKEN.encode("ascii"), f"{pid}:{challenge}:{project}".encode("utf-8"), hashlib.sha256,
    ).hexdigest()
    return JsonResponse({"pid": pid, "proof": proof, "project_proof": project_proof})


@csrf_exempt
def resource(request, operations, **path_values):
    if not authorized(request):
        return JsonResponse({"error": "Unauthorized."}, status=401)
    return dispatch_resource(request, operations, **path_values)


def dispatch_resource(request, operations, **path_values):
    operation_name = operations.get(request.method)
    if operation_name is None:
        response = JsonResponse({"error": "Method not allowed."}, status=405)
        response["Allow"] = ", ".join(operations)
        return response
    try:
        if request.method == "GET":
            data = {}
            for key, values in request.GET.lists():
                if len(values) != 1:
                    raise ValueError(f"Duplicate query parameter: {key}.")
                value = values[0]
                if key in ("limit", "offset", "run_id", "decision_id", "parent_id"):
                    if not re.fullmatch(r"[0-9]{1,19}", value):
                        raise ValueError(f"{key} must be an integer.")
                    value = int(value)
                data[key] = value
            if request.body:
                raise ValueError("GET requests cannot contain a body.")
        elif request.method in ("POST", "PATCH"):
            if request.GET:
                raise ValueError("Query parameters are not supported for this method.")
            data = payload(request)
        else:
            if request.GET or request.body:
                raise ValueError("DELETE requests cannot contain a body or query parameters.")
            data = {}
        if data.keys() & path_values.keys():
            raise ValueError("Resource identifiers must be specified only in the path.")
        data.update(path_values)
    except ValueError as error:
        return JsonResponse({"error": str(error)}, status=400)
    from .mcp_tasks import McpInputError, OPERATIONS

    try:
        return OPERATIONS[operation_name](request, data)
    except McpInputError as error:
        return JsonResponse({"error": str(error)}, status=400)
