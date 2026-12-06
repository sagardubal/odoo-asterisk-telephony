/*
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

    Call waiting state machine (services/waiting_call.esm.js), with fake
    timers and a fake SIP session.
*/
import {expect, test} from "@odoo/hoot";
import {WAIT_RING_MS, WaitingCall} from "@pbx_telephony/services/waiting_call.esm";

function setup() {
    const log = [];
    const timers = {
        list: [],
        setTimeout(fn, ms) {
            const t = {fn, ms, kind: "timeout"};
            this.list.push(t);
            return t;
        },
        clearTimeout(t) {
            this.list = this.list.filter((x) => x !== t);
        },
        setInterval(fn, ms) {
            const t = {fn, ms, kind: "interval"};
            this.list.push(t);
            return t;
        },
        clearInterval(t) {
            this.list = this.list.filter((x) => x !== t);
        },
        fire(kind) {
            for (const t of this.list.filter((x) => x.kind === kind)) {
                t.fn();
            }
        },
    };
    const wc = new WaitingCall({
        reject: (s) => log.push(["reject", s.id]),
        beep: () => log.push(["beep"]),
        stopBeep: () => log.push(["stopBeep"]),
        missed: (number, name) => log.push(["missed", number, name]),
        timers,
    });
    return {wc, log, timers};
}

test("waiting call: decline rejects with 486 and stops the beep", async () => {
    const {wc, log, timers} = setup();
    expect(wc.offer({id: 2}, "9990012345")).toBe("waiting");
    expect(wc.active).toBe(true);
    expect(timers.list.find((t) => t.kind === "timeout").ms).toBe(WAIT_RING_MS);
    timers.fire("interval");
    wc.decline();
    expect(wc.active).toBe(false);
    expect(timers.list.length).toBe(0);
    expect(log).toEqual([["beep"], ["beep"], ["stopBeep"], ["reject", 2]]);
});

test("waiting call: unanswered after the ring time is rejected and noted", async () => {
    const {wc, log, timers} = setup();
    wc.offer({id: 3}, "101");
    wc.setName({id: 99}, "wrong session ignored");
    expect(wc.name).toBe("");
    timers.fire("timeout");
    expect(wc.active).toBe(false);
    expect(log.slice(-2)).toEqual([["reject", 3], ["missed", "101", ""]]);
});

test("waiting call: only one waits, a third call is rejected at once", async () => {
    const {wc, log} = setup();
    const first = {id: 4};
    wc.offer(first, "111");
    expect(wc.offer({id: 5}, "222")).toBe("rejected");
    // hoot (Odoo 18) has no toContain: compare the log entries as JSON
    const entries = log.map((l) => JSON.stringify(l));
    expect(entries.includes(JSON.stringify(["reject", 5]))).toBe(true);
    expect(entries.includes(JSON.stringify(["missed", "222", ""]))).toBe(true);
    expect(wc.take()).toBe(first);
    expect(wc.active).toBe(false);
    expect(log.filter((l) => l[0] === "reject").length).toBe(1);
});

test("waiting call: caller hangs up", async () => {
    const {wc, log, timers} = setup();
    const s = {id: 6};
    wc.offer(s, "333");
    wc.setName(s, "Acme Traders");
    expect(wc.cancelled({id: 7})).toBe(false);
    expect(wc.cancelled(s)).toBe(true);
    expect(wc.active).toBe(false);
    expect(timers.list.length).toBe(0);
    expect(log.at(-1)).toEqual(["missed", "333", "Acme Traders"]);
    expect(log.some((l) => l[0] === "reject")).toBe(false);
});

test("waiting call: a reject that throws (already cancelled) is harmless", async () => {
    const wc = new WaitingCall({
        reject: () => {
            throw new Error("Invalid session state");
        },
        beep: () => null,
        stopBeep: () => null,
        missed: () => null,
        timers: {setTimeout: () => 1, clearTimeout: () => null, setInterval: () => 2, clearInterval: () => null},
    });
    wc.offer({id: 8}, "444");
    expect(() => wc.decline()).not.toThrow();
    expect(wc.active).toBe(false);
});
