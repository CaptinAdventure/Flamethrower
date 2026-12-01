from .architect_tasks import architect_task_context, project_task_context
from .conversations import conversation_instructions
from .models import AgentRun, Task


def build_initial_prompt(run):
    stage, request_text, plan, context = run.stage, run.request_snapshot, run.plan_snapshot, run.context_snapshot
    if stage == AgentRun.PROJECT:
        return (
            "Answer the human's project-wide question using available project evidence. "
            "Distinguish verified facts from assumptions and report uncertainty. "
            "Do not modify project files, commit, push, publish, or change tasks or links directly. "
            "Agent permissions are not a sandbox; use tools only as needed for this question.\n\n"
            f"QUESTION:\n{request_text}\n\n"
            "If you need a human decision, use an available question form, or end a turn with:\n"
            "FLAMETHROWER_QUESTION\n<question and context>\nEND_FLAMETHROWER_QUESTION"
            + project_task_context()
            + "\n\nWhen finished, end your response with exactly one block, without a Markdown fence:\n"
            "FLAMETHROWER_PROJECT_ANSWER\n<answer, evidence, and uncertainties>\nEND_FLAMETHROWER_PROJECT_ANSWER"
        )
    instructions = {
        Task.Stage.ARCHITECT: (
            "Act as Architect for the following human-approved request. Inspect relevant project context "
            "and propose one implementation-useful design, including affected components, dependencies, "
            "risks, permissions, verification, alternatives, and two Mermaid diagrams. "
            "Distinguish verified facts from assumptions. Record each material unverified claim as a separate "
            "investigation question, including what is known and why the answer matters. "
            "Do not implement changes, edit project files, run project commands, or approve your own design. "
            "If the request or scope is unclear, stop and explain the decision needed."
        ),
        Task.Stage.DEVELOPER: (
            "Implement the following human-approved request and plan, including the implementation rather than "
            "documentation alone unless the approved scope explicitly says otherwise. Investigate and resolve "
            "implementation details within the approved scope. If an unresolved decision or prerequisite prevents "
            "safe completion, explain the concrete blocker, evidence, and options, then ask the human what to do. "
            "Do not signal completion for partial work, documentation-only work, or an unresolved blocker."
        ),
        Task.Stage.TESTING: "Test the implementation against the approved request and plan. Do not implement fixes or modify project files except test-generated artifacts. Report commands, actual results, failures, and untested areas.",
        Task.Stage.REVIEW: "Independently review the implementation against the approved request, plan, and provided test evidence. Do not modify project files. Report actionable findings and uncertainties; do not claim an independent review occurred merely because this session ran.",
    }
    if stage not in instructions:
        raise RuntimeError(f"Unsupported agent stage: {stage}")
    prompt = (
        f"{instructions[stage]} Preserve unrelated work. Do not commit, push, publish, or perform "
        f"operations outside the approved {'request' if stage == Task.Stage.ARCHITECT else 'plan'}. "
        "Report only work actually performed; do not claim "
        "unrun checks passed.\n\n"
        f"REQUEST:\n{request_text}\n\n"
        f"{'EXISTING UNAPPROVED PLAN' if stage == Task.Stage.ARCHITECT else 'APPROVED PLAN'}:\n{plan}"
    )
    if context:
        prompt += f"\n\nHUMAN-RECORDED CONTEXT:\n{context}"
    prompt += conversation_instructions(run.task_id)
    prompt += (
        "\n\nIf you need a human decision, use an available question form. If none is available, "
        "end your response with exactly this block and wait for an answer:\n"
        "FLAMETHROWER_QUESTION\n<the question and any necessary context>\nEND_FLAMETHROWER_QUESTION\n"
        "Do not treat an answer as permission to change the approved request or plan."
    )
    if stage == Task.Stage.ARCHITECT:
        prompt += architect_task_context(run.pk)
        prompt += (
            "\n\nIf a complete design is ready for human review, end your final response with "
            "exactly one block containing valid JSON in this format, without a Markdown fence around the block:\n"
            "FLAMETHROWER_ARCHITECT_PLAN_JSON\n"
            '{"summary":"recommendation","design":"implementation design in Markdown",'
            '"affected_components":["component and impact"],"dependencies":["dependency"],'
            '"risks":["risk"],"permissions":["permission"],"verification":["verification step"],'
            '"alternatives":["alternative"],"diagrams":["Mermaid source","Mermaid source"],'
            '"unverified":[{"title":"short title","question":"specific investigation question",'
            '"context":"known evidence and why this matters"}]}\n'
            "END_FLAMETHROWER_ARCHITECT_PLAN_JSON\n"
            "All fields are required. Use arrays of strings for each named section; an empty array means none. "
            "Provide exactly two Mermaid sources without code fences. Each array may have at most 20 entries. "
            "Do not label assumptions as verified. If a decision blocks the design, ask a question without a plan block."
        )
    prompt += (
        "\n\nIf a prerequisite blocks this work, or useful related work belongs outside the approved scope, "
        "create unapproved draft tasks without implementing that separate work. Check existing tasks where available "
        "to avoid duplicates. End a turn with only one deferred-task block, using valid JSON and no Markdown fence:\n"
        "FLAMETHROWER_DEFERRED_TASKS\n"
        '{"tasks":[{"title":"short title","request":"self-contained work and why it matters","relationship":"prerequisite"}]}\n'
        "END_FLAMETHROWER_DEFERRED_TASKS\n"
        "relationship is prerequisite if the new task blocks this task, follow_up if this task blocks the new task, "
        "or related for other work; omit it for related. Each title must be 1–200 characters and each request "
        "1–20000 characters; create at most 20 tasks per run. Wait for the result before continuing. "
        "Drafts and links are saved immediately, require human review, and do not enforce execution order. "
        "Creating a draft does not complete the work or change the approved request or plan. "
        "If a prerequisite prevents completion, explain it and ask the human for direction in a separate question turn. "
        "Do not mark incomplete work complete."
    )
    if stage in (Task.Stage.TESTING, Task.Stage.REVIEW):
        prompt += (
            "\n\nWhen reporting a gate result, end your final response with exactly one gate recommendation block in the following format, "
            "using valid JSON with string values and no Markdown code fence:\n"
            "FLAMETHROWER_GATE_RECOMMENDATION\n"
            '{"result":"passed|failed|unverified","recommendation":"advance|rework|hold",'
            '"summary":"concise conclusion","evidence":"actual commands, results, or findings",'
            '"untested":"what was not verified","reason":"why this action is recommended"}\n'
            "END_FLAMETHROWER_GATE_RECOMMENDATION\n"
            "Choose one value for result and recommendation, not the pipe-separated examples. "
            "Recommend advance only for passed, and never claim checks or review were performed "
            "when they were not. Use unverified and hold when evidence is insufficient. "
            "Recommend rework or hold for failed or unverified results. The human decides whether to accept."
        )
    elif stage != Task.Stage.ARCHITECT:
        prompt += (
            "\nWhen the approved implementation is complete, end with this final completion signal:\n"
            "FLAMETHROWER_DEVELOPER_COMPLETE\nEND_FLAMETHROWER_DEVELOPER_COMPLETE"
        )
    return prompt
