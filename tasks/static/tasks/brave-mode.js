(() => {
    document.addEventListener("submit", (event) => {
        const form = event.target;
        if (!form.matches("[data-brave-mode-form]") ||
            form.elements.enabled.value !== "true" || form.elements.confirmed.value === "true") return;
        event.preventDefault();
        const dialog = form.closest("#brave-mode-settings").querySelector("[data-brave-mode-dialog]");
        if (typeof dialog.showModal === "function") {
            dialog.showModal();
        } else {
            const scope = form.dataset.braveModeEpic === "true"
                ? " Future child-task runs in this epic will also start with Brave Mode enabled; existing child runs are unchanged."
                : " Directly automatic task continuations inherit this setting.";
            const warning = "Permission prompts, including pending prompts, will be allowed without asking you, even for destructive operations.";
            if (!window.confirm(`Enable Brave Mode for this run? ${warning}${scope}`)) return;
            form.elements.confirmed.value = "true";
            form.requestSubmit();
        }
    });

    document.addEventListener("click", (event) => {
        const button = event.target.closest("[data-brave-mode-cancel], [data-brave-mode-confirm]");
        if (!button) return;
        const card = button.closest("#brave-mode-settings");
        card.querySelector("[data-brave-mode-dialog]").close();
        const form = card.querySelector("[data-brave-mode-form]");
        if (button.hasAttribute("data-brave-mode-confirm")) {
            form.elements.confirmed.value = "true";
            form.requestSubmit();
        } else {
            form.querySelector("[data-brave-mode-toggle]").focus();
        }
    });
})();
