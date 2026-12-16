(() => {
    const root = document.getElementById("project-chat");
    const select = document.getElementById("chat-session");
    const create = document.getElementById("chat-create");
    const remove = document.getElementById("chat-delete");
    const composer = document.getElementById("chat-composer");
    const message = document.getElementById("chat-message");
    const transcript = document.getElementById("chat-transcript");
    const activity = document.getElementById("chat-activity");
    const error = document.getElementById("chat-error");
    const liveStatus = document.getElementById("live-status");
    const csrf = create.querySelector("[name=csrfmiddlewaretoken]").value;
    const blockedStatuses = new Set(["pending", "starting", "running", "waiting", "waiting_answer", "interrupted"]);
    const drafts = new Map();
    let selected = "";
    let busy = false;
    let polling = false;
    let generation = 0;
    let blocked = false;
    let ready = false;
    let validationHeld = false;
    let storageAvailable = true;
    try {
        sessionStorage.setItem("flamethrower-chat-storage-check", "1");
        sessionStorage.removeItem("flamethrower-chat-storage-check");
    } catch (problem) {
        storageAvailable = false;
        error.textContent = "Session storage is unavailable. Chat submission is disabled to prevent duplicate turns after a retry.";
    }

    const url = (pattern, id) => pattern.replace("/0/", `/${id}/`);
    const pendingKey = (id) => `flamethrower-chat-pending-${id}`;
    function pending(id) {
        if (!storageAvailable) return null;
        const value = sessionStorage.getItem(pendingKey(id));
        return value ? JSON.parse(value) : null;
    }
    function controls() {
        if (busy) document.body.dataset.actionPending = "chat";
        else if (document.body.dataset.actionPending === "chat") delete document.body.dataset.actionPending;
        select.disabled = busy;
        create.querySelector("button").disabled = busy;
        remove.disabled = busy || !selected;
        message.disabled = !selected || busy;
        message.readOnly = Boolean(selected && pending(selected));
        composer.querySelector("button").disabled = !selected || busy || !ready || !storageAvailable || (blocked && !pending(selected));
    }
    async function jsonRequest(path, options = {}) {
        const response = await fetch(path, {
            cache: "no-store", ...options,
            headers: {"Content-Type": "application/json", "X-CSRFToken": csrf, ...options.headers},
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
        return data;
    }
    function showTurns(turns) {
        const snapshot = JSON.stringify(turns);
        if (transcript.dataset.snapshot === snapshot) return;
        const nodes = [];
        for (const turn of turns) {
            const section = document.createElement("section");
            const heading = document.createElement("h3");
            heading.textContent = `Turn ${turn.sequence} · ${turn.status.replaceAll("_", " ")}`;
            const userLabel = document.createElement("strong");
            userLabel.textContent = "You";
            const user = document.createElement("div");
            user.className = "content";
            user.textContent = turn.user_message;
            section.append(heading, userLabel, user);
            const entries = [];
            for (const entry of turn.transcript) {
                if (entry.kind === "message" && entries.at(-1)?.kind === "message") {
                    entries.at(-1).content += entry.content;
                } else {
                    entries.push({...entry});
                }
            }
            for (const entry of entries) {
                const label = document.createElement("strong");
                label.textContent = entry.kind === "question" ? "Agent question" : entry.kind === "answer" ? "Your answer" :
                    turn.status === "interrupted" || turn.status === "acknowledged"
                        ? "Agent (interrupted output, unverified)" : "Agent (unverified)";
                const content = document.createElement("div");
                content.className = "content";
                content.textContent = entry.kind === "message" ? entry.content
                    .replaceAll("END_FLAMETHROWER_CHAT_ANSWER", "")
                    .replaceAll("FLAMETHROWER_CHAT_ANSWER", "")
                    .replaceAll("END_FLAMETHROWER_PROJECT_ANSWER", "")
                    .replaceAll("FLAMETHROWER_PROJECT_ANSWER", "").trim()
                    : typeof entry.content === "string" ? entry.content : JSON.stringify(entry.content, null, 2);
                section.append(label, content);
            }
            if (turn.error) {
                const runError = document.createElement("p");
                runError.setAttribute("role", "alert");
                runError.textContent = turn.error;
                section.append(runError);
            }
            const link = document.createElement("a");
            link.href = url(root.dataset.runUrl, turn.run_id);
            link.textContent = `Run #${turn.run_id} history`;
            section.append(link);
            nodes.push(section);
        }
        transcript.replaceChildren(...nodes);
        transcript.dataset.snapshot = snapshot;
    }
    function activityInUse() {
        const selection = window.getSelection();
        return validationHeld || activity.contains(document.activeElement) ||
            activity.querySelector("details[open], dialog[open]") ||
            [...activity.querySelectorAll("input:not([type=hidden]), textarea, select")].some((field) => {
                if (field.tagName === "SELECT") {
                    return [...field.options].some((option) => option.selected !== option.defaultSelected);
                }
                if (field.type === "checkbox" || field.type === "radio") return field.checked !== field.defaultChecked;
                return field.value !== field.defaultValue;
            }) ||
            (selection && !selection.isCollapsed && activity.contains(selection.anchorNode));
    }
    function setActivity(page, force = false) {
        const next = page.getElementById("session-activity-page");
        if (!next) return false;
        const fingerprint = (element) => {
            const copy = element.cloneNode(true);
            for (const token of copy.querySelectorAll('input[name="csrfmiddlewaretoken"]')) token.setAttribute("value", "");
            for (const diagram of copy.querySelectorAll("[data-mermaid-container]")) diagram.replaceWith(diagram.querySelector("pre"));
            return copy.innerHTML;
        };
        if (activity.firstElementChild && fingerprint(activity.firstElementChild) === fingerprint(next) && !force) {
            if (!activityInUse()) liveStatus.textContent = "";
            return true;
        }
        if (!force && activityInUse()) {
            liveStatus.textContent = "Run activity updates paused while you use its controls.";
            return false;
        }
        if (validationHeld) next.setAttribute("data-settings-errors", "");
        activity.replaceChildren(next);
        document.dispatchEvent(new Event("flamethrower:content-updated"));
        liveStatus.textContent = "";
        return true;
    }
    async function refresh() {
        if (polling || busy) return;
        polling = true;
        const version = generation;
        const id = selected;
        try {
            const listing = await jsonRequest(root.dataset.sessionsUrl);
            if (version !== generation) return;
            select.replaceChildren(new Option("Select a session", ""));
            for (const session of listing.sessions) select.add(new Option(session.title, String(session.id)));
            select.value = id;
            if (id && !listing.sessions.some((session) => String(session.id) === id)) {
                throw new Error("This chat session is no longer available.");
            }
            if (!id) return;
            const data = await jsonRequest(url(root.dataset.sessionUrl, id));
            if (version !== generation) return;
            showTurns(data.turns);
            const last = data.turns.at(-1);
            blocked = Boolean(last && blockedStatuses.has(last.status));
            ready = true;
            controls();
            const runUrl = last ? url(root.dataset.runUrl, last.run_id) : "";
            if (runUrl !== (root.dataset.taskDetailUrl || "")) {
                root.dataset.taskDetailUrl = runUrl;
                validationHeld = false;
                activity.replaceChildren();
                document.dispatchEvent(new Event("flamethrower:content-updated"));
            }
            if (last && !activity.firstElementChild) {
                const response = await fetch(runUrl, {cache: "no-store"});
                if (!response.ok) throw new Error(`Run activity: HTTP ${response.status}`);
                const page = new DOMParser().parseFromString(await response.text(), "text/html");
                if (version === generation) setActivity(page);
            } else if (!last) {
                activity.replaceChildren();
                root.dataset.taskDetailUrl = "";
                document.dispatchEvent(new Event("flamethrower:content-updated"));
            }
        } catch (problem) {
            if (version === generation) liveStatus.textContent = `Live update failed: ${problem.message}`;
        } finally {
            polling = false;
        }
    }
    function choose(id) {
        if (selected) drafts.set(selected, message.value);
        selected = id;
        generation++;
        blocked = false;
        ready = false;
        validationHeld = false;
        transcript.replaceChildren();
        delete transcript.dataset.snapshot;
        activity.replaceChildren();
        if (storageAvailable) error.textContent = "";
        liveStatus.textContent = "";
        const saved = id ? pending(id) : null;
        message.value = saved?.message ?? drafts.get(id) ?? "";
        const pageUrl = new URL(window.location.href);
        if (id) pageUrl.searchParams.set("chat", id);
        else pageUrl.searchParams.delete("chat");
        history.replaceState(null, "", pageUrl);
        controls();
        refresh();
    }
    select.addEventListener("change", () => choose(select.value));
    create.addEventListener("submit", async (event) => {
        event.preventDefault();
        busy = true;
        generation++;
        controls();
        error.textContent = "";
        try {
            const data = await jsonRequest(root.dataset.sessionsUrl, {
                method: "POST", body: JSON.stringify({title: create.elements.title.value}),
            });
            busy = false;
            choose(String(data.session.id));
        } catch (problem) {
            error.textContent = problem.message;
        } finally {
            busy = false;
            controls();
        }
    });
    remove.addEventListener("click", async () => {
        if (!window.confirm("Deleting hides this chat session, but its run history, conversation content, and task-change audit remain stored. This is not privacy erasure. Delete this session?")) return;
        busy = true;
        generation++;
        controls();
        error.textContent = "";
        try {
            await jsonRequest(url(root.dataset.sessionUrl, selected), {
                method: "DELETE", body: JSON.stringify({confirm_retention: true}),
            });
            if (storageAvailable) sessionStorage.removeItem(pendingKey(selected));
            busy = false;
            choose("");
        } catch (problem) {
            error.textContent = problem.message;
        } finally {
            busy = false;
            controls();
        }
    });
    composer.addEventListener("submit", async (event) => {
        event.preventDefault();
        const id = selected;
        const text = message.value;
        error.textContent = "";
        try {
            let request = pending(id);
            const retrying = Boolean(request);
            if (request && request.message !== text) {
                throw new Error("The previous submission may have succeeded. Restore its message and retry before sending another.");
            }
            if (!request) {
                request = {message: text, key: crypto.randomUUID()};
                sessionStorage.setItem(pendingKey(id), JSON.stringify(request));
            }
            busy = true;
            generation++;
            controls();
            const response = await fetch(url(root.dataset.turnsUrl, id), {
                method: "POST",
                headers: {"Content-Type": "application/json", "X-CSRFToken": csrf, "Idempotency-Key": request.key},
                body: JSON.stringify({message: text}),
            });
            const data = await response.json();
            if (!response.ok) {
                if (response.status < 500 && !(retrying && response.status === 409)) sessionStorage.removeItem(pendingKey(id));
                throw new Error(data.error || `HTTP ${response.status}`);
            }
            sessionStorage.removeItem(pendingKey(id));
            if (message.value === text) message.value = "";
            drafts.set(id, message.value);
        } catch (problem) {
            error.textContent = pending(id)
                ? `${problem.message} Retry this message to resolve its submission safely.`
                : problem.message;
        } finally {
            busy = false;
            controls();
            refresh();
        }
    });
    document.addEventListener("submit", async (event) => {
        if (event.defaultPrevented || !activity.contains(event.target)) return;
        event.preventDefault();
        const form = event.target;
        const data = new FormData(form);
        if (event.submitter?.name) data.append(event.submitter.name, event.submitter.value);
        busy = true;
        generation++;
        controls();
        error.textContent = "";
        try {
            const response = await fetch(form.action, {method: "POST", body: data});
            const page = new DOMParser().parseFromString(await response.text(), "text/html");
            if (!response.ok) {
                validationHeld = true;
                if (!setActivity(page, true)) {
                    error.textContent = page.querySelector("main")?.textContent.trim() || `HTTP ${response.status}`;
                }
            } else {
                validationHeld = false;
                setActivity(page, true);
            }
        } catch (problem) {
            error.textContent = problem.message;
        } finally {
            busy = false;
            controls();
            refresh();
        }
    });
    const initial = new URL(window.location.href).searchParams.get("chat");
    choose(/^\d+$/.test(initial || "") ? initial : "");
    setInterval(refresh, 3000);
})();
