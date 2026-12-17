(() => {
    const root = document.getElementById("project-chat");
    const sessions = document.getElementById("chat-sessions");
    const create = document.getElementById("chat-create");
    const composer = document.getElementById("chat-composer");
    const message = document.getElementById("chat-message");
    const model = document.getElementById("chat-model");
    const brave = document.getElementById("chat-brave");
    const stream = document.getElementById("chat-stream");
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
        create.querySelector("button").disabled = busy;
        sessions.querySelectorAll("button").forEach((button) => {
            button.disabled = busy;
        });
        message.disabled = !selected || busy;
        message.readOnly = Boolean(selected && pending(selected));
        model.disabled = !selected || busy || Boolean(selected && pending(selected));
        brave.disabled = !selected || busy || Boolean(selected && pending(selected));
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
        const atBottom = stream.scrollHeight - stream.scrollTop - stream.clientHeight < 80;
        const nodes = [];
        if (!turns.length) {
            const empty = document.createElement("p");
            empty.className = "chat-empty";
            empty.textContent = "Send a message to start the conversation.";
            nodes.push(empty);
        }
        for (const turn of turns) {
            const section = document.createElement("section");
            section.className = "chat-turn";
            const userBubble = document.createElement("div");
            userBubble.className = "chat-bubble chat-bubble-user";
            const userLabel = document.createElement("strong");
            userLabel.textContent = "You";
            const user = document.createElement("div");
            user.className = "content";
            user.textContent = turn.user_message;
            userBubble.append(userLabel, user);
            section.append(userBubble);
            for (const entry of turn.rendered_transcript) {
                const bubble = document.createElement("div");
                bubble.className = `chat-bubble ${entry.kind === "answer" ? "chat-bubble-user" : "chat-bubble-agent"}`;
                const label = document.createElement("strong");
                label.textContent = entry.kind === "question" ? "Agent question" : entry.kind === "answer" ? "You" : "Agent";
                const content = document.createElement("div");
                if (entry.kind === "message" || entry.kind === "question") {
                    content.className = "markdown";
                    content.innerHTML = entry.html;
                } else {
                    content.className = "content";
                    content.textContent = typeof entry.content === "string" ? entry.content :
                        Object.entries(entry.content).map(([key, value]) => `${key}: ${typeof value === "string" ? value : JSON.stringify(value)}`).join("\n");
                }
                if (!content.textContent) continue;
                bubble.append(label, content);
                section.append(bubble);
            }
            const status = document.createElement("p");
            status.className = "chat-turn-status";
            status.textContent = blockedStatuses.has(turn.status) && turn.status !== "interrupted"
                ? (turn.status === "waiting_answer" ? "Agent needs your answer." :
                    turn.status === "waiting" ? "Agent needs permission." : "Agent is responding…")
                : turn.status === "completed" ? "Agent response is not independently verified."
                    : `Turn ${turn.status.replaceAll("_", " ")}${turn.status === "interrupted" || turn.status === "acknowledged" ? " · output unverified" : ""}`;
            section.append(status);
            if (turn.error) {
                const runError = document.createElement("p");
                runError.setAttribute("role", "alert");
                runError.textContent = turn.error;
                section.append(runError);
            }
            const link = document.createElement("a");
            link.href = url(root.dataset.runUrl, turn.run_id);
            link.textContent = "Turn history";
            link.className = "chat-turn-history";
            section.append(link);
            nodes.push(section);
        }
        transcript.replaceChildren(...nodes);
        transcript.dataset.snapshot = snapshot;
        if (atBottom) stream.scrollTop = stream.scrollHeight;
        document.dispatchEvent(new Event("flamethrower:content-updated"));
    }

    function showSessions(items) {
        const snapshot = JSON.stringify([items, selected]);
        if (sessions.dataset.snapshot === snapshot) return;
        const nodes = items.map((session) => {
            const row = document.createElement("div");
            row.className = "chat-session-row";
            row.dataset.sessionId = session.id;
            const button = document.createElement("button");
            button.type = "button";
            button.className = "secondary chat-session-select";
            button.textContent = `${session.title} #${session.id}`;
            button.setAttribute("aria-pressed", String(String(session.id) === selected));
            button.addEventListener("click", () => choose(String(session.id)));
            const remove = document.createElement("button");
            remove.type = "button";
            remove.className = "secondary chat-session-delete";
            remove.textContent = "×";
            remove.setAttribute("aria-label", `Delete ${session.title} #${session.id}`);
            remove.addEventListener("click", () => deleteSession(String(session.id)));
            row.append(button, remove);
            return row;
        });
        sessions.replaceChildren(...nodes);
        sessions.dataset.snapshot = snapshot;
        controls();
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
        const atBottom = stream.scrollHeight - stream.scrollTop - stream.clientHeight < 80;
        activity.replaceChildren(next);
        if (atBottom) stream.scrollTop = stream.scrollHeight;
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
            showSessions(listing.sessions);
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
        model.value = saved?.model ?? "";
        brave.checked = saved?.brave_mode ?? false;
        const pageUrl = new URL(window.location.href);
        if (id) pageUrl.searchParams.set("chat", id);
        else pageUrl.searchParams.delete("chat");
        history.replaceState(null, "", pageUrl);
        controls();
        refresh();
    }

    brave.addEventListener("change", () => {
        if (brave.checked && !window.confirm("Enable Brave Mode for the next message? Permission prompts will be automatically allowed, including destructive commands, sensitive data access, and network operations. This is not a sandbox.")) {
            brave.checked = false;
        }
    });
    create.addEventListener("submit", async (event) => {
        event.preventDefault();
        busy = true;
        generation++;
        controls();
        error.textContent = "";
        try {
            const data = await jsonRequest(root.dataset.sessionsUrl, {
                method: "POST", body: JSON.stringify({title: "New session"}),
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

    async function deleteSession(id) {
        if (!window.confirm("Deleting hides this chat session, but its run history, conversation content, and task-change audit remain stored. This is not privacy erasure. Delete this session?")) return;
        busy = true;
        generation++;
        controls();
        error.textContent = "";
        try {
            await jsonRequest(url(root.dataset.sessionUrl, id), {
                method: "DELETE", body: JSON.stringify({confirm_retention: true}),
            });
            if (storageAvailable) sessionStorage.removeItem(pendingKey(id));
            drafts.delete(id);
            busy = false;
            if (selected === id) choose("");
            else refresh();
        } catch (problem) {
            error.textContent = problem.message;
        } finally {
            busy = false;
            controls();
        }
    }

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
                request = {message: text, key: crypto.randomUUID(), model: model.value, brave_mode: brave.checked};
                sessionStorage.setItem(pendingKey(id), JSON.stringify(request));
            }
            busy = true;
            generation++;
            controls();
            const response = await fetch(url(root.dataset.turnsUrl, id), {
                method: "POST",
                headers: {"Content-Type": "application/json", "X-CSRFToken": csrf, "Idempotency-Key": request.key},
                body: JSON.stringify({
                    message: request.message,
                    brave_mode: request.brave_mode || false,
                    confirm_brave_mode: request.brave_mode || false,
                    endpoint_id: request.model ? Number(request.model.split(":", 1)[0]) : null,
                    model_id: request.model ? request.model.slice(request.model.indexOf(":") + 1) : "",
                }),
            });
            const data = await response.json();
            if (!response.ok) {
                if (response.status < 500 && !(retrying && response.status === 409)) sessionStorage.removeItem(pendingKey(id));
                throw new Error(data.error || `HTTP ${response.status}`);
            }
            sessionStorage.removeItem(pendingKey(id));
            if (message.value === text) message.value = "";
            drafts.set(id, message.value);
            stream.scrollTop = stream.scrollHeight;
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
    setInterval(refresh, 1000);
})();
