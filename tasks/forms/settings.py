from django import forms
from pathlib import Path

from ..models import RepositorySettings, SimilaritySettings, ToolingProposal


class ProjectToolingForm(forms.ModelForm):
    class Meta:
        model = RepositorySettings
        fields = ["tooling"]
        labels = {"tooling": "Tooling guide"}
        widgets = {
            "tooling": forms.Textarea(attrs={
                "rows": 14,
                "placeholder": "Build commands:\nRun commands:\nReusable scripts:\nArtifact locations:\nKnown pitfalls:",
            }),
        }


class ToolingProposalForm(forms.ModelForm):
    class Meta:
        model = ToolingProposal
        fields = ["purpose", "command", "usage", "pitfalls"]


class ToolingDecisionForm(forms.Form):
    action = forms.ChoiceField(choices=[("approve", "Approve"), ("reject", "Reject")], widget=forms.HiddenInput)
    entry = forms.CharField(
        label="Entry to add to the trusted guide", required=False, max_length=4000,
        widget=forms.Textarea(attrs={"rows": 10}),
    )

    def clean(self):
        data = super().clean()
        if data.get("action") == "approve" and not data.get("entry") and "entry" not in self.errors:
            self.add_error("entry", "Review and enter the tooling guidance before approving.")
        return data


class SimilaritySettingsForm(forms.ModelForm):
    threshold = forms.FloatField(min_value=-1, max_value=1, help_text="Minimum cosine similarity (-1 to 1).")
    max_results = forms.IntegerField(min_value=1, max_value=100, help_text="Maximum suggestions per task.")
    max_tokens = forms.IntegerField(min_value=8, max_value=512, help_text="Maximum model tokens per task (including special tokens). Changing this reindexes all tasks.")

    class Meta:
        model = SimilaritySettings
        fields = ["threshold", "max_results", "max_tokens"]


class SafeReadPathsForm(forms.Form):
    safe_read_paths = forms.CharField(
        label="New allowed path",
        help_text="An absolute, existing file or directory. Symlinks are saved as their resolved targets.",
    )

    def clean_safe_read_paths(self):
        value = self.cleaned_data["safe_read_paths"]
        path = Path(value)
        if not path.is_absolute():
            raise forms.ValidationError("Use an absolute path: %(path)s", params={"path": value})
        try:
            resolved = path.resolve(strict=True)
            if resolved.is_dir():
                kind = "directory"
            elif resolved.is_file():
                kind = "file"
            else:
                raise forms.ValidationError("Not a regular file or directory: %(path)s", params={"path": value})
        except (OSError, RuntimeError, ValueError) as error:
            raise forms.ValidationError(
                "Cannot access path %(path)s: %(error)s", params={"path": value, "error": str(error)},
            ) from error
        return {"path": str(resolved), "kind": kind}
