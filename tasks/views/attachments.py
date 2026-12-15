from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_GET

from ..models import TaskVisualAttachment


@require_GET
def task_attachment_image(request, task_id, attachment_id):
    attachment = get_object_or_404(
        TaskVisualAttachment.objects.filter(task_id=task_id), pk=attachment_id,
    )
    response = FileResponse(
        attachment.image.open("rb"), content_type="image/png",
        headers={
            "Content-Disposition": 'inline; filename="attachment.png"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
    return response
