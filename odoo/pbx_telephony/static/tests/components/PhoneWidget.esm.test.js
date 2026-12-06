/*
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

    Phone widget: History / Contacts (every FreePBX number) /
    Dialpad / Redial, plus the reactive-proxy regressions of 2 Oct 2026
    (no incoming audio; Mute silencing what you hear), run in a real
    browser against the real (reactive) agent service.
*/
import {click, insertText, start, startServer} from "@mail/../tests/mail_test_helpers";
import {describe, expect, test} from "@odoo/hoot";
import {
    directoryStatusClass,
    filterDirectory,
    redialTarget,
} from "@pbx_telephony/utils/utils.esm";
import {getService, patchWithCleanup} from "@web/../tests/web_test_helpers";
import {reactive, toRaw} from "@odoo/owl";
import {VoipAgent} from "@pbx_telephony/services/voip_agent_service.esm";
import {animationFrame} from "@odoo/hoot-dom";
import {defineVoipModels} from "../voip_test_helpers.esm";
import {session} from "@web/session";

defineVoipModels();

const ROWS = [
    {number: "117", name: "Grace & Erin & Fiona", label: "Shared desk", people: "Grace Sample, Erin Sample"},
    {number: "139", name: "Alice Example", label: "Desk", people: ""},
    {number: "401", name: "Sales", label: "Team", people: ""},
];

describe("plain helpers", () => {
    test("filterDirectory: name, number, label, people; empty search = all", () => {
        expect(filterDirectory(ROWS, "")).toEqual(ROWS);
        expect(filterDirectory(ROWS, "  ")).toEqual(ROWS);
        expect(filterDirectory(ROWS, "alice").map((r) => r.number)).toEqual(["139"]);
        expect(filterDirectory(ROWS, "13").map((r) => r.number)).toEqual(["139"]);
        expect(filterDirectory(ROWS, "erin").map((r) => r.number)).toEqual(["117"]);
        expect(filterDirectory(ROWS, "team").map((r) => r.number)).toEqual(["401"]);
        expect(filterDirectory(null, "x")).toEqual([]);
    });
    test("redialTarget and status dots", () => {
        expect(redialTarget({number: " +919990000002 "})).toBe("+919990000002");
        expect(redialTarget({number: ""})).toBe("");
        expect(redialTarget(false)).toBe("");
        expect(redialTarget({number: 12})).toBe("");
        expect(directoryStatusClass({status: "online"})).toBe("text-success");
        expect(directoryStatusClass({status: "offline"})).toBe("text-danger");
        expect(directoryStatusClass({})).toBe("text-muted");
    });
});

async function openPhone() {
    patchWithCleanup(session, {...session, voip: {pbx_id: 1}});
    await start();
    click(".o_menu_systray .o_nav_entry[title='Softphone']");
    await animationFrame();
    const calls = [];
    const agent = getService("voip_agent_oca");
    patchWithCleanup(agent, {
        call(args) {
            calls.push(args);
        },
    });
    return calls;
}

test("tabs: History first, then Contacts and Activities; footer Dialpad / Redial / Call", async () => {
    await openPhone();
    const tabs = [...document.querySelectorAll(".o_voip_softphone .nav-tabs .nav-link")];
    expect(tabs.map((a) => a.textContent.trim())).toEqual(["History", "Contacts", "Activities"]);
    expect(".o_voip_softphone .nav-link.active").toHaveText("History");
    expect(".o_voip_softphone .o_pbx_call_filters button").toHaveCount(4);
    expect(".o_voip_softphone_footer button[title='Dialpad']").toHaveCount(1);
    expect(".o_voip_softphone_footer button[title='Redial']").toHaveCount(1);
    expect(".o_voip_softphone_footer button[title='Call']").toHaveCount(1);
    click(".o_voip_softphone_footer button[title='Dialpad']");
    await animationFrame();
    expect(".o_voip_softphone .o_numpad_button").toHaveCount(12);
});

test("Contacts: every FreePBX number above the customers, searchable, click = call", async () => {
    const pyEnv = await startServer();
    pyEnv["res.partner"].create({name: "Acme Traders", mobile: "9990012345"});
    const calls = await openPhone();
    click(".o_voip_softphone li a[name='partner_list']");
    await animationFrame();
    await animationFrame();
    expect(".o_voip_softphone .o_pbx_directory_item").toHaveCount(4);
    expect(".o_voip_softphone .o_pbx_directory_item[data-number='117']").toHaveText(/Shared desk 117/);
    expect(".o_voip_softphone .o_pbx_directory_item[data-number='117'] .fa-circle").toHaveClass(
        "text-success"
    );
    expect(".o_voip_softphone .o_voip_partner_item").toHaveCount(1);
    await insertText(".o_voip_softphone input[placeholder='Search']", "erin");
    await animationFrame();
    expect(".o_voip_softphone .o_pbx_directory_item").toHaveCount(1);
    click(".o_voip_softphone .o_pbx_directory_item[data-number='117']");
    await animationFrame();
    expect(calls).toEqual([{number: "117"}]);
});

test("Redial calls my last outgoing number; nothing to redial = a warning", async () => {
    const pyEnv = await startServer();
    const calls = await openPhone();
    click(".o_voip_softphone_footer button[title='Redial']");
    await animationFrame();
    await animationFrame();
    expect(calls).toEqual([]);
    expect(".o_notification").toHaveText(/No outgoing call to redial yet/);
    pyEnv["voip.call"].create([
        {phone_number: "+919990000001", type_call: "outgoing", pbx_id: 1, user_id: pyEnv.user.id},
        {phone_number: "+919990000002", type_call: "outgoing", pbx_id: 1, user_id: pyEnv.user.id},
        {phone_number: "+919990000003", type_call: "incoming", pbx_id: 1, user_id: pyEnv.user.id},
    ]);
    click(".o_voip_softphone_footer button[title='Redial']");
    await animationFrame();
    await animationFrame();
    expect(calls).toEqual([{number: "+919990000002"}]);
});

/*
    2 Oct 2026: the agent service is an Owl reactive() proxy, so
    this.session (read through the proxy) is a proxy of the SIP session
    while the state-change listener gets the raw session. A plain !== made
    every call "another call" and skipped setCallAudio: no incoming audio.
    These tests build the REAL VoipAgent (reactive, as in production) with
    a fake SIP session and check the audio really gets attached.
*/
function fakeAgent() {
    const voip = reactive({mode: "test", tones: {}});
    const services = {
        voip_oca: voip,
        multi_tab: {isOnMainTab: () => false},
        orm: {call: async () => ({}), silent: {call: async () => ({})}},
        notification: {add: () => null},
        "mail.store": {Call: {insert: (c) => c}, Persona: {insert: (p) => p}},
    };
    return new VoipAgent({}, services);
}

function fakeSession() {
    const track = new MediaStreamTrackStub();
    const state = {receivers: [], senders: []};
    return {
        state,
        track,
        sessionDescriptionHandler: {
            peerConnection: {getReceivers: () => [{track: track.real}]},
            remoteMediaStream: {},
            enableReceiverTracks(on) {
                state.receivers.push(on);
            },
            enableSenderTracks(on) {
                state.senders.push(on);
            },
        },
    };
}

class MediaStreamTrackStub {
    constructor() {
        // a real audio track from a real (silent) WebAudio source
        const ctx = new AudioContext();
        const dest = ctx.createMediaStreamDestination();
        ctx.createOscillator().connect(dest);
        this.real = dest.stream.getAudioTracks()[0];
    }
}

const SIP_STUB = {
    SessionState: {
        Initial: "Initial",
        Establishing: "Establishing",
        Established: "Established",
        Terminating: "Terminating",
        Terminated: "Terminated",
    },
};

test("reactive agent: an established call attaches the incoming audio (toRaw)", async () => {
    patchWithCleanup(window, {SIP: SIP_STUB});
    const agent = fakeAgent();
    expect(toRaw(agent) !== agent).toBe(true); // the service really is a proxy
    const session = fakeSession();
    agent.session = session; // stored through the proxy, as _takeIncoming does
    expect(agent.session === session).toBe(false); // the trap of 2 Oct
    agent._onSessionStateChange("Established", session); // listener gets the raw one
    const src = toRaw(agent).callAudio.srcObject;
    expect(src instanceof MediaStream).toBe(true);
    expect(src.getAudioTracks().length).toBe(1);
});

test("reactive agent: a late event of another call is ignored", async () => {
    patchWithCleanup(window, {SIP: SIP_STUB});
    const agent = fakeAgent();
    agent.session = fakeSession();
    agent._onSessionStateChange("Established", fakeSession());
    expect(toRaw(agent).callAudio.srcObject).toBe(null);
});

test("Mute keeps the incoming audio; Hold stops both directions", async () => {
    const agent = fakeAgent();
    const session = fakeSession();
    agent.session = session;
    agent.isMuted = true;
    agent.updateCallAudio();
    expect(session.state.receivers.at(-1)).toBe(true);
    expect(session.state.senders.at(-1)).toBe(false);
    agent.isMuted = false;
    agent.isHolded = true;
    agent.updateCallAudio();
    expect(session.state.receivers.at(-1)).toBe(false);
    expect(session.state.senders.at(-1)).toBe(false);
});
