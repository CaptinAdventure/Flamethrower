(() => {
    const disclosure = document.querySelector(".header-settings");
    if (!disclosure) return;
    const summary = disclosure.querySelector("summary");
    const pendingIndicators = disclosure.querySelectorAll("[data-pending-indicator]");
    const statusUrl = disclosure.dataset.pendingStatusUrl;
    let requestNumber = 0;
    let lastAppliedRequest = 0;

    const refreshPendingStatus = async () => {
        const currentRequest = ++requestNumber;
        try {
            const response = await fetch(statusUrl, {
                headers: {Accept: "application/json"},
                credentials: "same-origin",
                cache: "no-store",
            });
            if (!response.ok) throw new Error(`Pending ACP status request failed: ${response.status}`);
            const status = await response.json();
            if (typeof status.pending !== "boolean") throw new Error("Invalid pending ACP status response");
            if (currentRequest < lastAppliedRequest) return;
            for (const indicator of pendingIndicators) indicator.hidden = !status.pending;
            lastAppliedRequest = currentRequest;
        } catch (error) {
            console.warn("Could not refresh pending ACP status", error);
        }
    };

    refreshPendingStatus();
    window.setInterval(refreshPendingStatus, 15000);

    document.addEventListener("click", (event) => {
        if (disclosure.open && !disclosure.contains(event.target)) disclosure.open = false;
    });
    document.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || !disclosure.open) return;
        event.preventDefault();
        event.stopPropagation();
        disclosure.open = false;
        summary.focus();
    });
})();
