import io
import tempfile
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from ..rabbit_gateway import conversation_request
from ..attachments import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS
from ..models import AgentRun, Task, TaskVisualAttachment

TOKEN = "test-token-with-at-least-thirty-two-characters"


def image_upload(image_format="PNG", size=(12, 8), name="source-image"):
    buffer = io.BytesIO()
    if image_format.upper() == "JPEG":
        Image.new("RGB", size, (20, 40, 60)).save(buffer, format=image_format)
    else:
        Image.new("RGBA", size, (20, 40, 60, 128)).save(buffer, format=image_format)
    return SimpleUploadedFile(name, buffer.getvalue(), content_type=f"image/{image_format.lower()}")


@override_settings(LOCAL_API_TOKEN=TOKEN)
class TaskAttachmentTests(TestCase):
    def setUp(self):
        self.media = tempfile.TemporaryDirectory()
        self.settings = override_settings(MEDIA_ROOT=Path(self.media.name))
        self.settings.enable()
        self.addCleanup(self.settings.disable)
        self.addCleanup(self.media.cleanup)
        self.task = Task.objects.create(title="Feature", request="Build it")
        self.other = Task.objects.create(title="Other", request="Other")
        self.browser = Client()
        self.api_headers = {"HTTP_AUTHORIZATION": f"Bearer {TOKEN}"}

    def attachment_for(self, task=None):
        return TaskVisualAttachment.objects.get(task=task or self.task)

    def test_creation_normalizes_and_stores_a_generated_png(self):
        response = self.browser.post(reverse("task_create"), {
            "title": "Screenshot request", "request": "Use this screenshot", "plan": "",
            "request_image": image_upload("JPEG", name="private-name.jpg"),
        })

        self.assertEqual(response.status_code, 302)
        task = Task.objects.get(title="Screenshot request")
        attachment = self.attachment_for(task)
        self.assertTrue(attachment.image.name.startswith(f"task-attachments/{task.pk}/"))
        self.assertTrue(attachment.image.name.endswith(".png"))
        self.assertNotIn("private-name", attachment.image.name)
        with attachment.image.open("rb") as stored_file:
            with Image.open(stored_file) as stored:
                self.assertEqual((stored.format, stored.size, stored.mode), ("PNG", (12, 8), "RGB"))
        self.assertEqual((task.version, task.stage_version), (0, 0))

    def test_invalid_images_are_rejected(self):
        unsupported = io.BytesIO()
        Image.new("RGB", (2, 2)).save(unsupported, format="TIFF")
        too_large = b"x" * (MAX_IMAGE_BYTES + 1)
        excessive_pixels = io.BytesIO()
        Image.new("RGB", (MAX_IMAGE_PIXELS + 1, 1)).save(excessive_pixels, format="PNG")

        for upload in (
                SimpleUploadedFile("bad.png", b"not an image"),
                SimpleUploadedFile("unsupported.tiff", unsupported.getvalue()),
                SimpleUploadedFile("large.png", too_large),
                SimpleUploadedFile("pixels.png", excessive_pixels.getvalue()),
        ):
            with self.subTest(name=upload.name):
                response = self.browser.post(reverse("task_create"), {
                    "title": "Invalid", "request": "Describe it", "plan": "", "request_image": upload,
                })
                self.assertEqual(response.status_code, 200)
                self.assertIn("request_image", response.context["form"].errors)
                self.assertFalse(Task.objects.filter(title="Invalid").exists())
        self.assertFalse(TaskVisualAttachment.objects.exists())

    def test_request_image_changes_increment_request_revision_and_reject_stale_edits(self):
        self.task.approval_state = Task.ApprovalState.PLAN_APPROVED
        self.task.stage = Task.Stage.DEVELOPER
        self.task.save()
        url = reverse("update_task_request", args=[self.task.pk])

        def update(version, stage_version, **extra):
            return self.browser.post(url, {
                "request": self.task.request, "version": version, "stage_version": stage_version, **extra,
            })

        first = update(0, 0, request_image=image_upload())
        self.assertEqual((first.status_code, first.json()["version"]), (200, 1))
        first_attachment = self.attachment_for()
        first_path = Path(first_attachment.image.path)
        self.task.refresh_from_db()
        self.assertEqual((self.task.approval_state, self.task.stage), ("draft", "draft"))

        stale = update(0, 0, request_image=image_upload("JPEG"))
        self.assertEqual(stale.status_code, 409)
        self.assertTrue(TaskVisualAttachment.objects.filter(pk=first_attachment.pk).exists())

        with self.captureOnCommitCallbacks(execute=True):
            replacement = update(1, 1, request_image=image_upload("WEBP"))
        self.assertEqual((replacement.status_code, replacement.json()["version"]), (200, 2))
        self.assertFalse(first_path.exists())
        current_attachment = self.attachment_for()
        self.assertNotEqual(current_attachment.pk, first_attachment.pk)

        removed = update(2, 2, remove_request_image="on")
        self.assertEqual((removed.status_code, removed.json()["version"]), (200, 3))
        self.assertFalse(TaskVisualAttachment.objects.filter(task=self.task).exists())

    def test_standalone_request_edit_accepts_an_image(self):
        response = self.browser.post(reverse("edit_task_request", args=[self.task.pk]), {
            "request": "Use this screenshot", "version": 0, "stage_version": 0,
            "request_image": image_upload(),
        })

        self.assertEqual(response.status_code, 302)
        self.task.refresh_from_db()
        self.assertEqual((self.task.request, self.task.version), ("Use this screenshot", 1))
        self.assertTrue(TaskVisualAttachment.objects.filter(task=self.task, comment__isnull=True).exists())

    def test_comment_upload_is_inline_and_does_not_change_request_revision(self):
        response = self.browser.post(reverse("task_conversation", args=[self.task.pk]), {
            "subject": "Screenshot feedback", "body": "Please update this area.",
            "image": image_upload(), "reply_to": "",
        })

        self.assertEqual(response.status_code, 302)
        comment = self.task.comments.get()
        attachment = comment.attachment
        self.assertEqual((attachment.task_id, attachment.comment_id), (self.task.pk, comment.pk))
        self.assertEqual((self.task.version, self.task.stage_version), (0, 0))
        page = self.browser.get(reverse("task_conversation", args=[self.task.pk]))
        self.assertContains(page, reverse("task_attachment_image", args=[self.task.pk, attachment.pk]))
        comment_json = self.browser.get(
            reverse("api_task_comments", args=[self.task.pk]),
            **self.api_headers,
        ).json()["results"][0]
        self.assertEqual(comment_json["attachment"]["id"], attachment.pk)
        self.assertNotIn("image_data", comment_json["attachment"])

    def test_screenshot_prompt_and_threaded_image_reply(self):
        from ..agent_prompts import build_initial_prompt
        from ..attachments import normalize_image, store_visual_attachment
        from ..models import TaskComment

        attachment = store_visual_attachment(self.task, normalize_image(image_upload()))
        run = AgentRun.objects.create(task=self.task, stage=Task.Stage.DEVELOPER, task_version=0,
                                      request_snapshot=self.task.request, plan_snapshot="")
        prompt = build_initial_prompt(run)
        self.assertIn(f"attachment #{attachment.pk}", prompt)
        self.assertIn("read_task_attachment_image", prompt)
        self.assertIn("reply_to the relevant comment", prompt)
        root = TaskComment.objects.create(task=self.task, sender="agent", subject="Question", body="Which area?")
        page = self.browser.get(reverse("task_conversation", args=[self.task.pk]))
        self.assertContains(page, f'data-comment-reply="{root.pk}"')
        response = self.browser.post(reverse("task_conversation", args=[self.task.pk]), {
            "subject": "Re: Question", "body": "Area 1 is the target", "reply_to": root.pk,
            "image": image_upload(),
        })
        self.assertEqual(response.status_code, 302)
        reply = self.task.comments.get(reply_to=root)
        self.assertEqual(reply.attachment.task_id, self.task.pk)
        self.task.refresh_from_db()
        self.assertEqual(self.task.version, 0)

    def test_browser_image_uploads_require_csrf(self):
        browser = Client(enforce_csrf_checks=True)
        response = browser.post(reverse("task_create"), {
            "title": "Blocked upload", "request": "Use this screenshot", "plan": "",
            "request_image": image_upload(),
        })
        self.assertEqual(response.status_code, 403)

        response = browser.post(reverse("edit_task_request", args=[self.task.pk]), {
            "request": "Use this screenshot", "version": 0, "stage_version": 0,
            "request_image": image_upload(),
        })
        self.assertEqual(response.status_code, 403)

        response = browser.post(reverse("task_conversation", args=[self.task.pk]), {
            "subject": "Screenshot feedback", "body": "Look here", "image": image_upload(),
        })
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Task.objects.filter(title="Blocked upload").exists())
        self.assertFalse(self.task.comments.exists())
        self.assertFalse(TaskVisualAttachment.objects.exists())

    def test_browser_and_worker_reads_are_task_scoped_and_worker_requires_authentication(self):
        image = image_upload()
        from ..attachments import normalize_image, store_visual_attachment

        attachment = store_visual_attachment(self.task, normalize_image(image))
        image_url = reverse("task_attachment_image", args=[self.task.pk, attachment.pk])
        response = self.browser.get(image_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertTrue(b"".join(response.streaming_content))
        self.assertEqual(self.browser.get(reverse(
            "task_attachment_image", args=[self.other.pk, attachment.pk],
        )).status_code, 404)

        api_url = reverse("api_task_attachment_image", args=[self.task.pk, attachment.pk])
        self.assertEqual(self.browser.get(api_url).status_code, 401)
        read = self.browser.get(api_url, **self.api_headers)
        self.assertEqual(read.status_code, 200)
        self.assertEqual(read.json()["content_type"], "image/png")
        self.assertEqual(self.browser.get(reverse(
            "api_task_attachment_image", args=[self.other.pk, attachment.pk],
        ), **self.api_headers).status_code, 404)

        run = AgentRun.objects.create(
            task=self.task, stage=self.task.stage, task_version=self.task.version,
            request_snapshot=self.task.request, plan_snapshot="", status=AgentRun.Status.RUNNING,
        )
        status, _ = conversation_request(run.pk, {
            "method": "GET", "endpoint": f"/api/tasks/{self.task.pk}/attachments/{attachment.pk}/",
            "payload": None,
        })
        self.assertEqual(status, 200)
        status, _ = conversation_request(run.pk, {
            "method": "GET", "endpoint": f"/api/tasks/{self.other.pk}/attachments/{attachment.pk}/",
            "payload": None,
        })
        self.assertEqual(status, 404)
        run.status = AgentRun.Status.COMPLETED
        run.save(update_fields=["status"])
        self.assertEqual(conversation_request(run.pk, {
            "method": "GET", "endpoint": f"/api/tasks/{self.task.pk}/attachments/{attachment.pk}/",
            "payload": None,
        })[0], 403)

    def test_task_deletion_removes_attachment_files(self):
        from ..attachments import normalize_image, store_visual_attachment

        attachment = store_visual_attachment(self.task, normalize_image(image_upload()))
        path = Path(attachment.image.path)
        with self.captureOnCommitCallbacks(execute=True):
            self.task.delete()
        self.assertFalse(path.exists())
