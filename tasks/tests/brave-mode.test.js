import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const script = await readFile(new URL("../static/tasks/brave-mode.js", import.meta.url), "utf8");

function setup(enabled = "true", task = false, modal = true) {
    const handlers = {};
    const dialog = {
        opened: false,
        close() {
            this.opened = false;
        },
    };
    if (modal) {
        dialog.showModal = function () {
            this.opened = true;
        };
    }
    const toggle = {
        focus() {
            this.focused = true;
        }
    };
    const card = {querySelector: (selector) => selector === "[data-brave-mode-dialog]" ? dialog : form};
    const form = {
        elements: {enabled: {value: enabled}, confirmed: {value: "false"}},
        dataset: {braveModeTask: task ? "true" : "false"},
        matches: () => true,
        closest: () => card,
        querySelector: () => toggle,
        requestSubmit() {
            this.submitted = true;
        },
    };
    const document = {
        addEventListener: (name, handler) => {
            handlers[name] = handler;
        }
    };
    let confirmationMessage;
    vm.runInNewContext(script, {
        document,
        window: {
            confirm: (message) => {
                confirmationMessage = message;
                return true;
            }
        },
    });
    const submit = () => {
        const event = {
            target: form, preventDefault() {
                this.prevented = true;
            }
        };
        handlers.submit(event);
        return event;
    };
    const click = (confirm) => handlers.click({
        target: {
            closest: () => ({
                closest: () => card, hasAttribute: () => confirm,
            })
        },
    });
    return {
        dialog, form, toggle, submit, click, get confirmationMessage() {
            return confirmationMessage;
        }
    };
}

test("enabling requires modal confirmation before submission", () => {
    const state = setup();
    assert.equal(state.submit().prevented, true);
    assert.equal(state.dialog.opened, true);
    assert.equal(state.form.submitted, undefined);
    state.click(true);
    assert.equal(state.dialog.opened, false);
    assert.equal(state.form.elements.confirmed.value, "true");
    assert.equal(state.form.submitted, true);
    assert.equal(state.submit().prevented, undefined);
});

test("cancelling leaves Brave Mode off and returns focus", () => {
    const state = setup();
    state.submit();
    state.click(false);
    assert.equal(state.dialog.opened, false);
    assert.equal(state.form.elements.confirmed.value, "false");
    assert.equal(state.form.submitted, undefined);
    assert.equal(state.toggle.focused, true);
});

test("disabling submits without a confirmation", () => {
    const state = setup("false");
    assert.equal(state.submit().prevented, undefined);
    assert.equal(state.dialog.opened, false);
});

test("fallback confirmation explains task and descendant scope and destructive permission bypass", () => {
    const state = setup("true", true, false);
    assert.equal(state.submit().prevented, true);
    assert.match(state.confirmationMessage, /active runs and future runs for this task and all descendants/);
    assert.match(state.confirmationMessage, /even for destructive operations/);
    assert.equal(state.form.submitted, true);
});
