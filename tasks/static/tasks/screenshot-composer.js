(() => {
    const states = new WeakMap();
    const selector = 'input[type="file"][name="request_image"], input[type="file"][name="image"]';

    function setup(input) {
        if (states.has(input)) return;
        const form = input.form;
        const container = document.createElement("div");
        container.className = "screenshot-composer";
        container.innerHTML = `
            <p class="muted">Paste, drop, or select a screenshot. Visual interpretation requires a vision-capable ACP/model; describe the image in text if it cannot inspect it.</p>
            <div data-screenshot-editor hidden>
                <div class="screenshot-tools" aria-label="Screenshot annotation tools">
                    <label>Tool <select data-tool><option value="arrow">Arrow</option><option value="box">Numbered box</option><option value="pen">Freehand</option><option value="text">Text label</option></select></label>
                    <label>Text label <input data-label type="text" maxlength="120"></label>
                    <button type="button" data-undo>Undo</button>
                </div>
                <canvas data-canvas aria-label="Screenshot annotation preview"></canvas>
                <div data-areas></div>
                <label><input type="checkbox" data-no-vision> My ACP/model cannot inspect images</label>
                <label data-description-label hidden>Text description of the screenshot
                    <textarea data-description rows="3"></textarea>
                </label>
            </div>
            <button type="button" data-discard hidden>Discard screenshot</button>
            <p role="status" data-screenshot-status></p>`;
        input.insertAdjacentElement("afterend", container);
        const editor = container.querySelector("[data-screenshot-editor]");
        const canvas = container.querySelector("canvas");
        const ctx = canvas.getContext("2d");
        const areas = container.querySelector("[data-areas]");
        const message = container.querySelector("[data-screenshot-status]");
        const tool = container.querySelector("[data-tool]");
        const label = container.querySelector("[data-label]");
        const noVision = container.querySelector("[data-no-vision]");
        const description = container.querySelector("[data-description]");

        function validateDescription() {
            description.setCustomValidity(
                noVision.checked && !description.value.trim() ? "Enter a text description of the screenshot." : "",
            );
            return description.checkValidity();
        }

        description.addEventListener("input", validateDescription);
        noVision.addEventListener("change", () => {
            container.querySelector("[data-description-label]").hidden = !noVision.checked;
            description.required = noVision.checked;
            validateDescription();
        });
        const state = {input, form, container, canvas, validateDescription, image: null, marks: [], drawing: null, pending: null, generation: 0, invalid: false};
        states.set(input, state);

        function render() {
            if (!state.image) return;
            ctx.drawImage(state.image, 0, 0);
            const size = Math.max(3, Math.round(Math.max(canvas.width, canvas.height) / 300));
            ctx.strokeStyle = "#ed2020";
            ctx.fillStyle = "#ed2020";
            ctx.lineWidth = size;
            ctx.lineJoin = "round";
            ctx.lineCap = "round";
            ctx.font = `bold ${Math.max(16, size * 5)}px sans-serif`;
            for (const mark of [...state.marks, ...(state.drawing ? [state.drawing] : [])]) {
                const {start, end} = mark;
                ctx.beginPath();
                if (mark.type === "box") {
                    ctx.strokeRect(start.x, start.y, end.x - start.x, end.y - start.y);
                    ctx.fillText(String(mark.number), start.x + size, Math.max(size * 5, start.y - size));
                } else if (mark.type === "text") {
                    ctx.fillText(mark.text, start.x, start.y);
                } else if (mark.type === "pen") {
                    ctx.moveTo(start.x, start.y);
                    for (const point of mark.points) ctx.lineTo(point.x, point.y);
                    ctx.stroke();
                } else {
                    const angle = Math.atan2(end.y - start.y, end.x - start.x);
                    const head = size * 5;
                    ctx.moveTo(start.x, start.y);
                    ctx.lineTo(end.x, end.y);
                    ctx.lineTo(end.x - head * Math.cos(angle - Math.PI / 6), end.y - head * Math.sin(angle - Math.PI / 6));
                    ctx.moveTo(end.x, end.y);
                    ctx.lineTo(end.x - head * Math.cos(angle + Math.PI / 6), end.y - head * Math.sin(angle + Math.PI / 6));
                    ctx.stroke();
                }
            }
        }

        function updateAreas() {
            areas.replaceChildren();
            for (const mark of state.marks.filter((item) => item.type === "box")) {
                const wrapper = document.createElement("label");
                wrapper.textContent = `Area ${mark.number} description (optional)`;
                const textarea = document.createElement("textarea");
                textarea.rows = 2;
                textarea.value = mark.description || "";
                textarea.addEventListener("input", () => {
                    mark.description = textarea.value;
                });
                wrapper.appendChild(textarea);
                areas.appendChild(wrapper);
            }
        }

        function reset() {
            state.generation++;
            input.value = "";
            if (state.image) state.image.close();
            state.image = null;
            state.marks = [];
            state.pending = null;
            state.invalid = false;
            noVision.checked = false;
            noVision.dispatchEvent(new Event("change"));
            description.value = "";
            editor.hidden = true;
            container.querySelector("[data-discard]").hidden = true;
            message.textContent = "";
        }

        async function load(file, generation) {
            if (!file) {
                reset();
                return;
            }
            try {
                if (file.size > 5 * 1024 * 1024) throw new Error("Images must be no larger than 5 MiB.");
                if (!["image/bmp", "image/gif", "image/jpeg", "image/png", "image/webp"].includes(file.type)) {
                    throw new Error("Choose a BMP, GIF, JPEG, PNG, or WebP image.");
                }
                const bitmap = await createImageBitmap(file);
                if (generation !== state.generation) {
                    bitmap.close();
                    return;
                }
                if (bitmap.width * bitmap.height > 20000000) {
                    bitmap.close();
                    throw new Error("Images must contain no more than 20 million pixels.");
                }
                if (state.image) state.image.close();
                state.image = bitmap;
                state.marks = [];
                description.value = "";
                validateDescription();
                canvas.width = bitmap.width;
                canvas.height = bitmap.height;
                editor.hidden = false;
                container.querySelector("[data-discard]").hidden = false;
                state.invalid = false;
                message.textContent = "";
                updateAreas();
                render();
            } catch (error) {
                if (generation !== state.generation) return;
                reset();
                state.invalid = true;
                container.querySelector("[data-discard]").hidden = false;
                message.textContent = `Could not load screenshot: ${error.message}`;
            }
        }

        function select(file) {
            const transfer = new DataTransfer();
            transfer.items.add(file);
            input.files = transfer.files;
            state.pending = load(file, ++state.generation);
        }

        input.addEventListener("change", () => {
            state.pending = load(input.files[0], ++state.generation);
        });
        input.addEventListener("screenshot:reset", reset);
        form.addEventListener("dragover", (event) => {
            if ([...event.dataTransfer.types].includes("Files")) event.preventDefault();
        });
        form.addEventListener("drop", (event) => {
            if (event.dataTransfer.files.length) {
                event.preventDefault();
                select(event.dataTransfer.files[0]);
            }
        });
        form.addEventListener("paste", (event) => {
            const file = [...event.clipboardData.items].find((item) => item.kind === "file" && item.type.startsWith("image/"))?.getAsFile();
            if (file) {
                event.preventDefault();
                select(file);
            }
        });

        function point(event) {
            const bounds = canvas.getBoundingClientRect();
            return {x: (event.clientX - bounds.left) * canvas.width / bounds.width, y: (event.clientY - bounds.top) * canvas.height / bounds.height};
        }

        canvas.addEventListener("pointerdown", (event) => {
            if (!state.image || event.button !== 0) return;
            const start = point(event);
            const type = tool.value;
            if (type === "text" && !label.value.trim()) {
                message.textContent = "Enter a text label before placing it.";
                label.focus();
                return;
            }
            message.textContent = "";
            state.drawing = {
                type, start, end: start, points: [], text: label.value.trim(),
                number: state.marks.filter((mark) => mark.type === "box").length + 1
            };
            canvas.setPointerCapture(event.pointerId);
            render();
        });
        canvas.addEventListener("pointermove", (event) => {
            if (!state.drawing) return;
            state.drawing.end = point(event);
            state.drawing.points.push(state.drawing.end);
            render();
        });
        canvas.addEventListener("pointerup", () => {
            if (!state.drawing) return;
            state.marks.push(state.drawing);
            state.drawing = null;
            updateAreas();
            render();
        });
        canvas.addEventListener("pointercancel", () => {
            state.drawing = null;
            render();
        });
        container.querySelector("[data-undo]").addEventListener("click", () => {
            state.marks.pop();
            updateAreas();
            render();
        });
        container.querySelector("[data-discard]").addEventListener("click", reset);
        form.addEventListener("formdata", (event) => {
            const field = input.name === "image" ? "body" : "request";
            let text = event.formData.get(field);
            if (field === "request" && (state.image || form.querySelector('[name="remove_request_image"]')?.checked)) {
                text = text.replace(/(?:\r?\n){2}\[Screenshot notes\]\r?\n[\s\S]*?\r?\n\[\/Screenshot notes\](?=\r?\n|$)/g, "");
                event.formData.set(field, text);
            }
            const descriptions = state.marks.filter((mark) => mark.type === "box" && mark.description?.trim())
                .map((mark) => `Area ${mark.number}: ${mark.description.trim()}`);
            if (noVision.checked && description.value.trim()) descriptions.unshift(`Screenshot description: ${description.value.trim()}`);
            if (!state.image || !descriptions.length) return;
            event.formData.set(field, `${text}\n\n[Screenshot notes]\n${descriptions.join("\n")}\n[/Screenshot notes]`);
        });
    }

    document.addEventListener("submit", async (event) => {
        const form = event.target;
        const input = form.querySelector(selector);
        const state = input && states.get(input);
        if (!state || form.dataset.screenshotReady === "true" || (!input.files.length && !state.pending && !state.invalid)) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        if (form.dataset.screenshotPreparing === "true") return;
        form.dataset.screenshotPreparing = "true";
        try {
            if (state.invalid) throw new Error("Choose a valid screenshot or discard it before submitting.");
            const generation = state.generation;
            await state.pending;
            if (generation !== state.generation) throw new Error("The screenshot changed; submit again.");
            if (!state.image) throw new Error("Choose a valid screenshot before submitting.");
            if (!state.validateDescription()) {
                state.container.querySelector("[data-description]").reportValidity();
                return;
            }
            const blob = await new Promise((resolve) => state.canvas.toBlob(resolve, "image/png"));
            if (generation !== state.generation) throw new Error("The screenshot changed; submit again.");
            if (!blob || blob.size > 5 * 1024 * 1024) throw new Error("The flattened PNG must be no larger than 5 MiB.");
            const transfer = new DataTransfer();
            transfer.items.add(new File([blob], "screenshot.png", {type: "image/png"}));
            input.files = transfer.files;
            form.dataset.screenshotReady = "true";
            if (event.submitter) form.requestSubmit(event.submitter);
            else form.requestSubmit();
        } catch (error) {
            state.container.querySelector("[data-screenshot-status]").textContent = error.message;
        } finally {
            delete form.dataset.screenshotReady;
            delete form.dataset.screenshotPreparing;
        }
    }, true);

    function initialize() {
        document.querySelectorAll(selector).forEach(setup);
    }

    initialize();
    document.addEventListener("flamethrower:content-updated", initialize);
})();
