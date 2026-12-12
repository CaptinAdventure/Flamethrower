from django import forms

from ..models import AcpEndpoint, AgentRun


class AcpEndpointForm(forms.ModelForm):
    class Meta:
        model = AcpEndpoint
        fields = ["name", "worker_id", "priority", "session_limit", "enabled"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["worker_id"].help_text = "Must match the RabbitMQ worker's --worker-id."
        self.fields["session_limit"].help_text = "Maximum for this endpoint; the worker's advertised limit also applies."

    def clean(self):
        data = super().clean()
        if (
                self.instance.pk and "worker_id" in self.changed_data
                and self.instance.runs.filter(status__in=(*AgentRun.ACTIVE, AgentRun.Status.INTERRUPTED)).exists()
        ):
            self.add_error(None, "Resolve active and interrupted runs before changing the worker ID.")
        return data

    def clean_name(self):
        return self.cleaned_data["name"].strip()
