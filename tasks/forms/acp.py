from django import forms

from ..models import AcpEndpoint, AgentRun, Task

MODEL_DEFAULT_CHOICES = (
    (Task.Stage.ARCHITECT, "Architect"),
    (Task.Stage.BREAKDOWN, "Breakdown"),
    (Task.Stage.DEVELOPER, "Developer"),
    (Task.Stage.TESTING, "Testing"),
    (Task.Stage.REVIEW, "Review"),
    (AgentRun.PROJECT, "Project inquiries"),
)


class AcpEndpointForm(forms.ModelForm):
    class Meta:
        model = AcpEndpoint
        fields = ["name", "worker_id", "priority", "session_limit", "enabled"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["worker_id"].help_text = "Must match the RabbitMQ worker's --worker-id."
        self.fields["session_limit"].help_text = "Maximum for this endpoint; the worker's advertised limit also applies."
        if self.instance.pk:
            models = self.instance.available_models if isinstance(self.instance.available_models, list) else []
            choices = [
                (item["id"], item["name"]) for item in models
                if isinstance(item, dict) and isinstance(item.get("id"), str)
                   and isinstance(item.get("name"), str)
            ]
            defaults = self.instance.default_models if isinstance(self.instance.default_models, dict) else {}
            for key, label in MODEL_DEFAULT_CHOICES:
                value = defaults.get(key, "")
                field_choices = [("", "Automatic"), *choices]
                if value and value not in dict(field_choices):
                    field_choices.append((value, f"{value} (not currently advertised)"))
                self.fields[f"model_{key}"] = forms.ChoiceField(
                    label=label, choices=field_choices, required=False, initial=value,
                )

    def clean(self):
        data = super().clean()
        if (
                self.instance.pk and "worker_id" in self.changed_data
                and self.instance.runs.filter(status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists()
        ):
            self.add_error(None, "Resolve active and interrupted runs before changing the worker ID.")
        if self.instance.pk and "worker_id" in self.changed_data:
            for key, _ in MODEL_DEFAULT_CHOICES:
                if data.get(f"model_{key}"):
                    self.add_error(f"model_{key}", "Select Automatic before changing the worker ID.")
        return data

    def clean_name(self):
        return self.cleaned_data["name"].strip()

    def save(self, commit=True):
        endpoint = super().save(commit=False)
        if endpoint.pk:
            defaults = dict(endpoint.default_models) if isinstance(endpoint.default_models, dict) else {}
            for key, _ in MODEL_DEFAULT_CHOICES:
                field = f"model_{key}"
                if field in self.data:
                    value = self.cleaned_data[field]
                    if value:
                        defaults[key] = value
                    else:
                        defaults.pop(key, None)
            if "worker_id" in self.changed_data:
                defaults = {}
            endpoint.default_models = defaults
        if commit:
            endpoint.save()
            self.save_m2m()
        return endpoint
