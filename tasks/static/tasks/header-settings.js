(() => {
  const disclosure = document.querySelector(".header-settings");
  if (!disclosure) return;
  const summary = disclosure.querySelector("summary");
  const pendingIndicators = disclosure.querySelectorAll("[data-pending-indicator]");
  const statusUrl = disclosure.dataset.pendingStatusUrl;

  const refreshPendingStatus = async () => {
    try {
      const response = await fetch(statusUrl, {
        headers: { Accept: "application/json" },
        credentials: "same-origin",
        cache: "no-store",
      });
      if (!response.ok) return;
      const status = await response.json();
      if (typeof status.pending !== "boolean") return;
      for (const indicator of pendingIndicators) indicator.hidden = !status.pending;
    } catch (_) {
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
