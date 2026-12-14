(() => {
    function initialize() {
        const root = document.querySelector("[data-task-tabs]");
        if (!root) return;
        const list = root.querySelector("[data-task-tab-list]");
        list.setAttribute("role", "tablist");
        for (const tab of list.querySelectorAll("[data-task-tab]")) {
            tab.setAttribute("role", "tab");
            tab.setAttribute("aria-controls", tab.dataset.taskTab);
        }
        for (const panel of root.querySelectorAll("[data-task-tab-panel]")) {
            panel.setAttribute("role", "tabpanel");
            panel.setAttribute("aria-labelledby", `tab-${panel.id}`);
            panel.tabIndex = 0;
        }
        activateFromHash(root);
    }

    function activate(root, id) {
        for (const tab of root.querySelectorAll("[data-task-tab]")) {
            const selected = tab.dataset.taskTab === id;
            tab.setAttribute("aria-selected", String(selected));
            tab.tabIndex = selected ? 0 : -1;
        }
        for (const panel of root.querySelectorAll("[data-task-tab-panel]")) {
            panel.hidden = panel.id !== id;
        }
    }

    function activateFromHash(root, scroll = false) {
        let target;
        try {
            target = document.getElementById(decodeURIComponent(window.location.hash.slice(1)));
        } catch {
            target = null;
        }
        const panel = target?.closest("[data-task-tab-panel]");
        activate(root, panel && root.contains(panel) ? panel.id : "overview");
        if (scroll && target?.id === "edit-plan-draft") target.open = true;
        if (scroll && target && panel && target !== panel) target.scrollIntoView();
    }

    function selectTab(root, tab, focus = false) {
        history.pushState(null, "", `#${tab.dataset.taskTab}`);
        activate(root, tab.dataset.taskTab);
        if (focus) tab.focus();
    }

    document.addEventListener("click", (event) => {
        const tab = event.target.closest("[data-task-tab]");
        if (!tab || event.defaultPrevented || event.button !== 0 ||
            event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        const root = tab.closest("[data-task-tabs]");
        if (!root) return;
        event.preventDefault();
        selectTab(root, tab);
    });

    document.addEventListener("keydown", (event) => {
        const tab = event.target.closest("[data-task-tab]");
        if (!tab || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
        const root = tab.closest("[data-task-tabs]");
        if (!root) return;
        const tabs = [...root.querySelectorAll("[data-task-tab]")];
        const index = tabs.indexOf(tab);
        const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 :
            (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
        event.preventDefault();
        selectTab(root, tabs[next], true);
    });

    window.addEventListener("hashchange", () => {
        const root = document.querySelector("[data-task-tabs]");
        if (root) activateFromHash(root, true);
    });
    document.addEventListener("flamethrower:content-updated", initialize);
    initialize();
    const root = document.querySelector("[data-task-tabs]");
    if (root && window.location.hash) activateFromHash(root, true);
})();
