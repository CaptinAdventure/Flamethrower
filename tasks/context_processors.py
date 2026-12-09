from .acp import unmatched_worker_presences


def pending_acp_status(request):
    return {"has_pending_acp": unmatched_worker_presences().exists()}
