import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const script = await readFile(new URL("../static/tasks/live.js", import.meta.url), "utf8");

function setup({fields = [], errors = false, modal = false, region = "task-settings", taskUrl = "/tasks/1/"} = {}) {
    let update;
    let fetchedUrl;
    let replaced = false;
    const liveStatus = {};
    const main = {};
    const next = {};
    const settings = {
        hasAttribute: () => errors,
        contains: () => false,
        querySelector: (selector) => modal && selector.includes("dialog[open]") ? {} : null,
        querySelectorAll: () => fields,
        cloneNode: () => ({innerHTML: "old settings", querySelectorAll: () => []}),
        replaceWith(value) {
            replaced = value === next;
        },
    };
    next.cloneNode = () => ({innerHTML: "new settings", querySelectorAll: () => []});
    const document = {
        body: {dataset: {}, classList: {contains: () => false}},
        getElementById: (id) => id === region ? settings : id === "live-status" ? liveStatus : null,
        querySelector: (selector) => selector === "main" ? main :
            selector === "[data-task-detail-url]" ? {dataset: {taskDetailUrl: taskUrl}} : null,
        addEventListener() {
        },
        dispatchEvent() {
        },
    };
    vm.runInNewContext(script, {
        document,
        window: {location: {href: "/tasks/1/acp/#settings"}, getSelection: () => null},
        setInterval(callback) {
            update = callback;
            return 1;
        },
        clearInterval() {
        },
        Event: class {
        },
        DOMParser: class {
            parseFromString() {
                return {getElementById: (id) => id === region ? next : null};
            }
        },
        fetch: async (url) => {
            fetchedUrl = url;
            return {ok: true, text: async () => ""};
        },
    });
    return {
        update: () => update(),
        get replaced() {
            return replaced;
        },
        get fetchedUrl() {
            return fetchedUrl;
        },
        get status() {
            return liveStatus.textContent;
        },
    };
}

test("linked task list refreshes from the link-management page", async () => {
    const state = setup({region: "task-links", taskUrl: "/tasks/1/links/manage/"});
    await state.update();
    assert.equal(state.fetchedUrl, "/tasks/1/links/manage/");
    assert.equal(state.replaced, true);
});

test("developer progress regions refresh when new reports arrive", async () => {
    for (const region of ["next-action", "epic-board"]) {
        const state = setup({region});
        await state.update();
        assert.equal(state.replaced, true);
    }
});

test("settings refresh uses the task detail URL even on an invalid POST response", async () => {
    const state = setup({
        fields: [{tagName: "SELECT", options: [{selected: true, defaultSelected: true}]}],
    });
    await state.update();
    assert.equal(state.fetchedUrl, "/tasks/1/");
    assert.equal(state.replaced, true);
});

test("unsaved settings, validation errors and open confirmation modals survive live updates", async () => {
    for (const options of [
        {fields: [{tagName: "TEXTAREA", value: "New reason", defaultValue: ""}]},
        {fields: [{tagName: "SELECT", options: [{selected: true, defaultSelected: false}]}]},
        {errors: true},
        {modal: true},
    ]) {
        const state = setup(options);
        await state.update();
        assert.equal(state.replaced, false);
        assert.match(state.status, /paused/);
    }
});
