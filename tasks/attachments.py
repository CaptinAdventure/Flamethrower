import hashlib
import io
import uuid
import warnings
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from PIL import Image, UnidentifiedImageError

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
SUPPORTED_IMAGE_FORMATS = {"BMP", "GIF", "JPEG", "PNG", "WEBP"}


@dataclass(frozen=True)
class NormalizedImage:
    content: bytes
    width: int
    height: int
    sha256: str


def normalize_image(upload):
    if upload.size > MAX_IMAGE_BYTES:
        raise ValidationError("Image uploads must be no larger than 5 MiB.")
    source = upload.read(MAX_IMAGE_BYTES + 1)
    if len(source) > MAX_IMAGE_BYTES:
        raise ValidationError("Image uploads must be no larger than 5 MiB.")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(source)) as image:
                if image.format not in SUPPORTED_IMAGE_FORMATS:
                    raise ValidationError("Use a BMP, GIF, JPEG, PNG, or WebP image.")
                width, height = image.size
                if width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
                    raise ValidationError("Images must contain no more than 20 million pixels.")
                image.seek(0)
                image.load()
                mode = "RGBA" if "transparency" in image.info or "A" in image.getbands() else "RGB"
                output = io.BytesIO()
                image.convert(mode).save(output, format="PNG", optimize=True)
    except ValidationError:
        raise
    except (
            Image.DecompressionBombError, Image.DecompressionBombWarning,
            UnidentifiedImageError, OSError, ValueError, SyntaxError, EOFError,
    ) as error:
        raise ValidationError("The uploaded file is not a valid supported image.") from error

    content = output.getvalue()
    if len(content) > MAX_IMAGE_BYTES:
        raise ValidationError("The normalized PNG must be no larger than 5 MiB.")
    return NormalizedImage(content, width, height, hashlib.sha256(content).hexdigest())


def store_visual_attachment(task, image, *, comment=None):
    from .models import TaskVisualAttachment

    if comment is not None and comment.task_id != task.pk:
        raise ValueError("The comment must belong to this task.")
    attachment = TaskVisualAttachment(
        task=task, comment=comment, width=image.width, height=image.height,
        byte_size=len(image.content), sha256=image.sha256,
    )
    try:
        attachment.image.save(
            "attachment.png", ContentFile(image.content), save=False,
        )
        attachment.save()
    except Exception:
        if attachment.image.name:
            attachment.image.storage.delete(attachment.image.name)
        raise
    return attachment


def set_request_attachment(task, image=None, *, remove=False):
    from .models import TaskVisualAttachment

    previous = TaskVisualAttachment.objects.filter(task=task, comment__isnull=True).first()
    if image is None:
        if not remove or previous is None:
            return False
    elif previous is not None and previous.sha256 == image.sha256:
        return False

    if previous is not None:
        previous.delete()
    if image is not None:
        store_visual_attachment(task, image)
    return True


def request_attachment_will_change(task, image=None, *, remove=False):
    from .models import TaskVisualAttachment

    previous = TaskVisualAttachment.objects.filter(task=task, comment__isnull=True).first()
    if image is not None:
        return previous is None or previous.sha256 != image.sha256
    return bool(remove and previous is not None)


def request_attachment(task):
    return task.visual_attachments.filter(comment__isnull=True).first()


def attachment_data(attachment):
    from django.urls import reverse

    return {
        "id": attachment.pk,
        "width": attachment.width,
        "height": attachment.height,
        "byte_size": attachment.byte_size,
        "content_type": "image/png",
        "image_url": reverse(
            "task_attachment_image", args=[attachment.task_id, attachment.pk],
        ),
    }


def delete_attachment_file(attachment):
    name = attachment.image.name
    storage = attachment.image.storage
    if name:
        transaction.on_commit(lambda: storage.delete(name))
