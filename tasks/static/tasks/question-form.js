(() => {
    const selectOther = (event) => {
        const text = event.target.closest("[data-question-other-text]");
        if (!text) return;
        const other = text.closest(".question-other")?.querySelector("[data-question-other]");
        if (!other || other.checked) return;
        if (other.type === "radio" || text.value.trim()) {
            other.checked = true;
            other.dispatchEvent(new Event("change", {bubbles: true}));
        }
    };
    document.addEventListener("focusin", selectOther);
    document.addEventListener("input", selectOther);
})();
