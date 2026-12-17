import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const script = await readFile(new URL("../static/tasks/task-tabs.js", import.meta.url), "utf8");

function setup(hash = "") {
    const handlers = {};
    const windowHandlers = {};
    const location = {hash};
    const tabs = ["overview", "history", "links", "conversation"].map((id) => ({
        dataset: {taskTab: id}, attrs: {},
        setAttribute(name, value) {
            this.attrs[name] = value;
        },
        closest(selector) {
            return selector === "[data-task-tabs]" ? root : this;
        },
        focus() {
            this.focused = true;
        },
    }));
    const panels = tabs.map((tab) => ({
        id: tab.dataset.taskTab, hidden: false, attrs: {},
        setAttribute(name, value) {
            this.attrs[name] = value;
        },
        closest() {
            return this;
        },
    }));
    const linkTarget = {
        closest: () => panels[2], scrollIntoView() {
            this.scrolled = true;
        }
    };
    const planEditor = {
        id: "edit-plan-draft", open: false, closest: () => panels[2], scrollIntoView() {
        },
    };
    const list = {
        setAttribute() {
        }, querySelectorAll: () => tabs
    };
    const root = {
        querySelector: () => list,
        querySelectorAll: (selector) => selector === "[data-task-tab]" ? tabs : panels,
        contains: (element) => panels.includes(element),
    };
    const document = {
        querySelector: () => root,
        getElementById: (id) => panels.find((panel) => panel.id === id) ||
            (id === "task-links" ? linkTarget : id === "edit-plan-draft" ? planEditor : null),
        addEventListener: (name, handler) => {
            handlers[name] = handler;
        },
    };
    const window = {
        location, addEventListener: (name, handler) => {
            windowHandlers[name] = handler;
        }
    };
    const history = {
        pushState: (_state, _title, url) => {
            location.hash = url;
        }
    };
    vm.runInNewContext(script, {document, window, history});
    return {tabs, panels, linkTarget, planEditor, handlers, windowHandlers, location};
}

test("plan editor deep link opens it without reopening it on live updates", () => {
    const state = setup("#edit-plan-draft");
    assert.equal(state.planEditor.open, true);
    state.planEditor.open = false;
    state.handlers["flamethrower:content-updated"]();
    assert.equal(state.planEditor.open, false);
});

test("deep links activate their containing tab and survive content updates", () => {
    const state = setup("#task-links");
    assert.deepEqual(state.panels.map((panel) => panel.hidden), [true, true, false, true]);
    assert.equal(state.tabs[2].attrs["aria-selected"], "true");
    assert.equal(state.linkTarget.scrolled, true);
    state.handlers["flamethrower:content-updated"]();
    assert.deepEqual(state.panels.map((panel) => panel.hidden), [true, true, false, true]);
    state.location.hash = "#history";
    state.windowHandlers.hashchange();
    assert.deepEqual(state.panels.map((panel) => panel.hidden), [true, false, true, true]);
});

test("tab clicks and keyboard navigation select and focus the correct panel", () => {
    const state = setup();
    let prevented = false;
    state.handlers.click({
        target: state.tabs[3], button: 0, preventDefault() {
            prevented = true;
        }
    });
    assert.equal(prevented, true);
    assert.equal(state.location.hash, "#conversation");
    assert.deepEqual(state.panels.map((panel) => panel.hidden), [true, true, true, false]);
    state.handlers.keydown({
        target: state.tabs[3], key: "ArrowRight", preventDefault() {
        }
    });
    assert.equal(state.location.hash, "#overview");
    assert.equal(state.tabs[0].focused, true);
    assert.equal(state.tabs[0].tabIndex, 0);
    assert.equal(state.tabs[3].tabIndex, -1);
});
