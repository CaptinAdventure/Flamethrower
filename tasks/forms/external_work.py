import json

from django import forms
from django.forms import formset_factory

from .workflow import StageForm
from ..models import GateDecision


class ExternalWorkForm(StageForm):
    testing_result = forms.ChoiceField(label="External Testing result", choices=GateDecision.Result.choices, initial="unverified")
    testing_evidence = forms.CharField(label="Testing evidence or what is unverified", max_length=10000, widget=forms.Textarea(attrs={"rows": 3}))
    testing_waiver = forms.CharField(label="Testing waiver reason", max_length=10000, required=False, widget=forms.Textarea(attrs={"rows": 2}))
    review_result = forms.ChoiceField(label="External Review result", choices=GateDecision.Result.choices, initial="unverified")
    review_evidence = forms.CharField(label="Review evidence or what is unverified", max_length=10000, widget=forms.Textarea(attrs={"rows": 3}))
    review_waiver = forms.CharField(label="Review waiver reason", max_length=10000, required=False, widget=forms.Textarea(attrs={"rows": 2}))

    def clean(self):
        values = super().clean()
        for stage in ("testing", "review"):
            result = values.get(f"{stage}_result")
            if result in (GateDecision.Result.FAILED, GateDecision.Result.UNVERIFIED) and not values.get(f"{stage}_waiver"):
                self.add_error(f"{stage}_waiver", "Explain the explicit waiver before finishing with a failed or unverified result.")
        return values


class ExternalWorkEntryForm(forms.Form):
    stage = forms.ChoiceField(choices=[
        ("", "Choose a stage"), ("planning", "Planning"), ("architect", "Architect"), ("developer", "Developer"),
        ("testing", "Testing"), ("review", "Review"), ("finished", "Finished"), ("other", "Other"),
    ])
    actor = forms.CharField(label="Who or what performed this", max_length=200)
    when = forms.CharField(label="When (optional, as reported)", max_length=100, required=False)
    description = forms.CharField(label="What happened", max_length=10000, widget=forms.Textarea(attrs={"rows": 3}))
    evidence = forms.CharField(label="Evidence or reference (optional)", max_length=10000, required=False, widget=forms.Textarea(attrs={"rows": 2}))


ExternalWorkEntryFormSet = formset_factory(ExternalWorkEntryForm, extra=1, min_num=1, max_num=50, validate_min=True, validate_max=True)


def external_payload(form, entries):
    events = [entry for entry in entries if entry]
    payload = {
        "events": events,
        "testing": {key: form.cleaned_data[f"testing_{key}"] for key in ("result", "evidence", "waiver")},
        "review": {key: form.cleaned_data[f"review_{key}"] for key in ("result", "evidence", "waiver")},
    }
    if not events or len(events) > 50:
        raise ValueError("Provide between 1 and 50 timeline entries.")
    if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > 60000:
        raise ValueError("External work history is too large; keep the combined record under 60000 bytes.")
    return payload
