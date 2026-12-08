from importlib.resources import files

from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_safe

from .skill_installer import SKILLS


@require_safe
def skill_index(request):
    entries = [
        {
            "name": f"{name}/SKILL.md",
            "url": reverse("skill_file", args=[name]),
            "target": f".agents/skills/{name}/SKILL.md",
        }
        for name in SKILLS
    ]
    entries.append({
        "name": "flamethrower-api/scripts/flamethrower_api.py",
        "url": reverse("skill_helper"),
        "target": ".agents/skills/flamethrower-api/scripts/flamethrower_api.py",
    })
    return render(request, "tasks/skill_index.html", {"entries": entries})


@require_safe
def skill_file(request, skill):
    if skill not in SKILLS:
        raise Http404
    resource = files("flamethrower").joinpath("skill_bundle", skill, "SKILL.md")
    return HttpResponse(resource.read_bytes(), content_type="text/markdown; charset=utf-8")


@require_safe
def skill_helper(request):
    resource = files("flamethrower").joinpath(
        "skill_bundle", "flamethrower-api", "scripts", "flamethrower_api.py",
    )
    return HttpResponse(resource.read_bytes(), content_type="text/plain; charset=utf-8")
