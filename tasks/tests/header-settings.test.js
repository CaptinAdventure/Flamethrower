import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const script = await readFile(new URL("../static/tasks/header-settings.js", import.meta.url), "utf8");

function setup(initialPending, fetch) {
    const indicators = [{hidden: !initialPending}, {hidden: !initialPending}];
    const disclosure = {
        dataset: {pendingStatusUrl: "/acps/pending-status/"},
        querySelector: () => ({}),
        querySelectorAll: () => indicators,
    };
    let poll;
    let interval;
    const warnings = [];
    vm.runInNewContext(script, {
        document: {
            querySelector: () => disclosure,
            addEventListener: () => {
            },
        },
        window: {
            setInterval: (callback, delay) => {
                poll = callback;
                interval = delay;
            }
        },
        fetch,
        console: {warn: (...args) => warnings.push(args)},
    });
    return {indicators, poll: () => poll(), interval, warnings};
}

const response = (pending) => ({ok: true, json: async () => ({pending})});
const flush = () => new Promise((resolve) => setImmediate(resolve));

test("polling updates both indicators when pending appears and clears", async () => {
    const replies = [response(false), response(true), response(false)];
    const requests = [];
    const state = setup(false, async (...args) => {
        requests.push(args);
        return replies.shift();
    });
    await flush();
    assert.equal(state.interval, 15000);
    assert.equal(requests[0][0], "/acps/pending-status/");
    assert.equal(requests[0][1].credentials, "same-origin");
    assert.deepEqual(state.indicators.map((item) => item.hidden), [true, true]);
    await state.poll();
    assert.deepEqual(state.indicators.map((item) => item.hidden), [false, false]);
    await state.poll();
    assert.deepEqual(state.indicators.map((item) => item.hidden), [true, true]);
});

test("failed and invalid polls preserve the last rendered state", async () => {
    const replies = [
        () => {
            throw new Error("network");
        },
        () => ({ok: false, status: 500}),
        () => ({ok: true, json: async () => ({pending: "false"})}),
        () => response(false),
        () => {
            throw new Error("network");
        },
    ];
    const state = setup(true, async () => replies.shift()());
    await flush();
    for (let i = 0; i < 2; i++) await state.poll();
    assert.deepEqual(state.indicators.map((item) => item.hidden), [false, false]);
    await state.poll();
    await state.poll();
    assert.deepEqual(state.indicators.map((item) => item.hidden), [true, true]);
    assert.equal(state.warnings.length, 4);
});

test("a slow poll does not block or overwrite a later successful poll", async () => {
    let resolveFirst;
    let calls = 0;
    const state = setup(true, () => {
        calls++;
        if (calls === 1) return new Promise((done) => {
            resolveFirst = done;
        });
        return Promise.resolve(response(false));
    });
    await state.poll();
    assert.equal(calls, 2);
    assert.deepEqual(state.indicators.map((item) => item.hidden), [true, true]);
    resolveFirst(response(true));
    await flush();
    assert.deepEqual(state.indicators.map((item) => item.hidden), [true, true]);
});
