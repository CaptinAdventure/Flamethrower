(() => {
    const add = document.getElementById("external-add-entry");
    const entries = document.getElementById("external-entries");
    const template = document.getElementById("external-empty-entry");
    const total = document.getElementById("id_events-TOTAL_FORMS");
    if (!add || !entries || !template || !total) return;
    add.addEventListener("click", () => {
        const index = Number(total.value);
        if (!Number.isInteger(index) || index >= 50) return;
        const wrapper = document.createElement("div");
        wrapper.innerHTML = template.innerHTML.replaceAll("__prefix__", String(index));
        entries.append(...wrapper.childNodes);
        total.value = String(index + 1);
        if (index + 1 >= 50) add.disabled = true;
    });
})();
