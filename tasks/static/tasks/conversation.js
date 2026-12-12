(() => {
    let updating = false;

    async function refresh() {
        if (document.hidden || updating) return;
        updating = true;
        const status = document.getElementById("conversation-status");
        try {
            const response = await fetch(window.location.pathname, {headers: {"Accept": "text/html"}});
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const page = new DOMParser().parseFromString(await response.text(), "text/html");
            for (const id of ["conversation-comments", "conversation-participants"]) {
                const current = document.getElementById(id);
                const updated = page.getElementById(id);
                if (!current || !updated) throw new Error("Missing conversation section");
                current.innerHTML = updated.innerHTML;
            }
            status.textContent = "";
        } catch (error) {
            status.textContent = "Could not refresh the conversation. Retrying shortly.";
            console.error("Could not refresh the conversation:", error);
        } finally {
            updating = false;
        }
    }

    window.setInterval(refresh, 5000);
})();
