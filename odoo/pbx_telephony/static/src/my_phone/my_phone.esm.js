/*
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

    My Phone: my calls, who to call next and
    my contacts on one page. Phones get four tabs and a bottom bar; wide
    screens get three columns (To call | My calls or Contacts | person +
    keypad). Calls go through the Odoo phone (voip_agent_oca.call), so they
    are recorded, show the company number and land in the history.
*/
import {Component, onWillStart, onWillUnmount, useEffect, useState} from "@odoo/owl";
import {directoryStatusClass, filterDirectory, fmtHMS} from "../utils/utils.esm";
import {SIZES} from "@web/core/ui/ui_service";
import {_t} from "@web/core/l10n/translation";
import {browser} from "@web/core/browser/browser";
import {deserializeDateTime} from "@web/core/l10n/dates";
import {registry} from "@web/core/registry";
import {useDebounced} from "@web/core/utils/timing";
import {useService} from "@web/core/utils/hooks";

const { DateTime } = luxon;

/** "Today 14:28", "Yesterday 18:02", "28 Oct 11:40" (local time). */
export function whenLabel(utcString, now = DateTime.local()) {
    if (!utcString) {
        return "";
    }
    const dt = deserializeDateTime(utcString);
    const time = dt.toFormat("HH:mm");
    const days = Math.round(now.startOf("day").diff(dt.startOf("day"), "days").days);
    if (days === 0) {
        return _t("Today %s", time);
    }
    if (days === 1) {
        return _t("Yesterday %s", time);
    }
    return `${dt.toFormat("d LLL")} ${time}`;
}

/** Day heading for the history list. */
export function dayLabel(utcString, now = DateTime.local()) {
    if (!utcString) {
        return "";
    }
    const dt = deserializeDateTime(utcString);
    const days = Math.round(now.startOf("day").diff(dt.startOf("day"), "days").days);
    if (days === 0) {
        return _t("Today");
    }
    if (days === 1) {
        return _t("Yesterday");
    }
    return dt.toFormat("ccc d LLL");
}

/** wa.me number: digits only, Indian 10-digit numbers get 91. */
export function whatsappNumber(number) {
    const digits = String(number || "").replace(/\D/g, "");
    if (digits.length === 10) {
        return `91${digits}`;
    }
    if (digits.length === 11 && digits.startsWith("0")) {
        return `91${digits.slice(1)}`;
    }
    return digits.length >= 11 ? digits : "";
}

export class PbxMyPhone extends Component {
    static template = "pbx_telephony.MyPhone";
    static props = ["*"];

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
        this.ui = useState(useService("ui"));
        this.voip = useState(useService("voip_oca"));
        this.agent = useService("voip_agent_oca");
        this.state = useState({
            tab: "todo",
            middle: "history",
            filter: "all",
            search: "",
            calls: [],
            hasMore: false,
            loadingCalls: false,
            summary: null,
            scope: "mine",
            contacts: [],
            sel: null,
            sheet: false,
            dial: "",
            ringOpen: false,
            hidden: [],
            // contact filters
            filters: {kind: "all", last: "any", state_id: "", sort: "recent"},
            colStatus: "all",
            showFilters: false,
            options: {tags: [], states: [], leads: false},
        });
        this.onSearch = useDebounced(() => this.reloadList(), 300);
        onWillStart(async () => {
            await Promise.all([
                this.loadSummary(),
                this.loadCalls(),
                this.voip.loadDirectory(),
                this.loadFilterOptions(),
            ]);
            this._loadHidden();
        });
        // refresh after a call ends (the softphone reports it a moment later)
        let wasInCall = this.voip.inCall;
        useEffect(
            (inCall) => {
                if (wasInCall && !inCall) {
                    this._refreshTimer = browser.setTimeout(() => this.refresh(), 2500);
                }
                wasInCall = inCall;
            },
            () => [this.voip.inCall]
        );
        onWillUnmount(() => browser.clearTimeout(this._refreshTimer));
    }

    // ------------------------------------------------------------------
    // layout
    // ------------------------------------------------------------------
    get isMobile() {
        return this.ui.size < SIZES.XL;
    }
    get tabs() {
        return [
            {key: "todo", label: _t("To call"), icon: "fa-star", badge: this.toCallCount},
            {key: "history", label: _t("Recent"), icon: "fa-history", badge: 0},
            {key: "contacts", label: _t("Contacts"), icon: "fa-address-book", badge: 0},
            {key: "keypad", label: _t("Keypad"), icon: "fa-th", badge: 0},
        ];
    }
    setTab(tab) {
        this.state.tab = tab;
        this.state.ringOpen = false;
        if (tab === "contacts" || tab === "history") {
            this.state.middle = tab;
            this.reloadList();
        }
    }
    setMiddle(view) {
        this.state.middle = view;
        this.reloadList();
    }

    // ------------------------------------------------------------------
    // data
    // ------------------------------------------------------------------
    async loadSummary() {
        this.state.summary = await this.orm.call("pbx.telephony.my.phone", "get_summary", []);
    }
    async loadCalls(more = false) {
        this.state.loadingCalls = true;
        try {
            const res = await this.orm.call("pbx.telephony.my.phone", "get_calls", [], {
                call_filter: this.state.filter,
                search: this.state.search,
                offset: more ? this.state.calls.length : 0,
                limit: 40,
            });
            this.state.calls = more ? [...this.state.calls, ...res.calls] : res.calls;
            this.state.hasMore = res.has_more;
        } finally {
            this.state.loadingCalls = false;
        }
    }
    async loadContacts() {
        if (this.state.scope === "team") {
            this.state.contacts = [];
            return;
        }
        this.state.contacts = await this.orm.call("pbx.telephony.my.phone", "get_contacts", [], {
            scope: this.state.scope,
            search: this.state.search,
            limit: 40,
            filters: {...this.state.filters},
        });
    }
    async loadFilterOptions() {
        try {
            this.state.options = await this.orm.call(
                "pbx.telephony.my.phone",
                "get_contact_filter_options",
                []
            );
        } catch {
            // filters stay at their defaults
        }
    }
    get kindOptions() {
        const out = [["all", _t("All types")]];
        for (const tag of this.state.options.tags || []) {
            out.push([`tag:${tag.id}`, tag.name]);
        }
        if (this.state.options.leads) {
            out.push(["lead", _t("Leads")]);
        }
        return out;
    }
    get lastOptions() {
        return [
            ["any", _t("Any time")],
            ["week", _t("Called this week")],
            ["quiet", _t("Not called in 30+ days")],
            ["never", _t("Never called")],
        ];
    }
    get statusOptions() {
        return [
            ["all", _t("All")],
            ["online", _t("Free / online")],
            ["offline", _t("Offline")],
        ];
    }
    get activeFilterCount() {
        if (this.state.scope === "team") {
            return this.state.colStatus === "all" ? 0 : 1;
        }
        const f = this.state.filters;
        return (
            (f.kind !== "all") + (f.last !== "any") + Boolean(f.state_id) + (f.sort !== "recent")
        );
    }
    isStateSelected(option) {
        return `${this.state.filters.state_id}` === `${option.id}`;
    }
    toggleFilters() {
        this.state.showFilters = !this.state.showFilters;
    }
    setFilterValue(key, ev) {
        this.state.filters[key] = ev.target.value;
        this.loadContacts();
    }
    setColStatus(ev) {
        this.state.colStatus = ev.target.value;
    }
    clearFilters() {
        this.state.filters = {kind: "all", last: "any", state_id: "", sort: "recent"};
        this.state.colStatus = "all";
        this.loadContacts();
    }
    reloadList() {
        return this.state.middle === "contacts" ? this.loadContacts() : this.loadCalls();
    }
    async refresh() {
        await Promise.all([this.loadSummary(), this.reloadList()]);
        if (this.state.sel) {
            await this.openPerson(this.state.sel, {keepSheet: true});
        }
    }
    setFilter(filter) {
        this.state.filter = filter;
        this.loadCalls();
    }
    setScope(scope) {
        this.state.scope = scope;
        this.loadContacts();
    }
    onSearchInput(ev) {
        this.state.search = ev.target.value;
        this.onSearch();
    }

    // ------------------------------------------------------------------
    // view helpers
    // ------------------------------------------------------------------
    get kpis() {
        const k = (this.state.summary && this.state.summary.kpis) || {};
        return [
            {label: _t("My calls today"), short: _t("calls today"), value: String(k.calls_today || 0), cls: ""},
            {label: _t("Talk time today"), short: _t("talk time"), value: fmtHMS(k.talk_seconds || 0), cls: ""},
            {label: _t("Missed, not called back"), short: _t("missed"), value: String(k.missed_open || 0), cls: "text-danger"},
            {label: _t("To call now"), short: _t("to call"), value: String(this.toCallCount), cls: "o_pbx_mp_accent"},
        ];
    }
    get retryRows() {
        const rows = (this.state.summary && this.state.summary.retry) || [];
        return rows.filter((r) => !this.state.hidden.includes(r.number));
    }
    get todoGroups() {
        const s = this.state.summary || {};
        const groups = [
            {
                key: "missed",
                title: _t("Missed, not called back"),
                cls: "text-danger",
                rows: (s.missed || []).map((r) => ({
                    key: `m${r.id}`,
                    name: r.name || r.number,
                    detail: r.count > 1
                        ? _t("%(when)s · rang %(count)s times", {when: whenLabel(r.date), count: r.count})
                        : _t("Missed %s", whenLabel(r.date)),
                    number: r.number,
                    partner_id: r.partner_id,
                    done: false,
                })),
            },
            {
                key: "activities",
                title: _t("Call activities due"),
                cls: "o_pbx_mp_accent",
                rows: (s.activities || []).map((a) => ({
                    key: `a${a.id}`,
                    name: a.name || a.res_name,
                    detail:
                        a.overdue_days > 1
                            ? _t("Overdue %(days)s days · %(summary)s", {days: a.overdue_days, summary: a.summary})
                            : a.overdue_days === 1
                              ? _t("Due yesterday · %s", a.summary)
                              : _t("Due today · %s", a.summary),
                    number: a.number,
                    partner_id: a.partner_id,
                    activity: a,
                    done: true,
                })),
            },
            {
                key: "retry",
                title: _t("No answer today – retry"),
                cls: "text-warning",
                rows: this.retryRows.map((r) => ({
                    key: `r${r.id}`,
                    name: r.name || r.number,
                    detail: r.tries > 1
                        ? _t("No answer %(when)s · %(tries)s tries today", {when: whenLabel(r.date), tries: r.tries})
                        : _t("No answer %s", whenLabel(r.date)),
                    number: r.number,
                    partner_id: r.partner_id,
                    retry: true,
                    done: true,
                })),
            },
        ];
        return groups.filter((g) => g.rows.length);
    }
    get toCallCount() {
        return this.todoGroups.reduce((n, g) => n + g.rows.length, 0);
    }
    get historyGroups() {
        const out = [];
        for (const call of this.state.calls) {
            const day = dayLabel(call.date);
            let group = out[out.length - 1];
            if (!group || group.day !== day) {
                group = {day, rows: []};
                out.push(group);
            }
            group.rows.push(call);
        }
        return out;
    }
    callIcon(call) {
        if (call.missed || (call.direction === "outbound" && !call.answered)) {
            return {icon: "fa-long-arrow-down fa-rotate-45", cls: "text-danger", title: _t("Missed / not answered")};
        }
        if (call.direction === "inbound") {
            return {icon: "fa-long-arrow-down", cls: "text-success", title: _t("Incoming")};
        }
        if (call.direction === "internal") {
            return {icon: "fa-exchange", cls: "text-muted", title: _t("Internal")};
        }
        return {icon: "fa-long-arrow-up", cls: "text-primary", title: _t("Outgoing")};
    }
    callDetail(call) {
        const time = whenLabel(call.date).split(" ").pop();
        if (call.answered) {
            return `${time} · ${fmtHMS(call.duration)}`;
        }
        const what = {busy: _t("busy"), failed: _t("failed"), voicemail: _t("voicemail")}[call.disposition]
            || (call.direction === "inbound" ? _t("missed") : _t("no answer"));
        return `${time} · ${what}`;
    }
    get filters() {
        return [
            ["all", _t("All")],
            ["missed", _t("Missed")],
            ["inbound", _t("Incoming")],
            ["outbound", _t("Outgoing")],
        ];
    }
    get scopes() {
        return [
            ["mine", _t("Mine")],
            ["team", _t("Colleagues")],
            ["all", _t("All")],
        ];
    }
    get colleagues() {
        const status = this.state.colStatus;
        return filterDirectory(this.voip.directory, this.state.search)
            .filter((row) => status === "all" || row.status === status)
            .slice(0, 80);
    }
    statusClass(row) {
        return directoryStatusClass(row);
    }
    initials(name) {
        const words = String(name || "?").replace(/@.*/, "").split(/[\s._-]+/).filter(Boolean);
        return ((words[0] || "?")[0] + (words[1] ? words[1][0] : "")).toUpperCase();
    }
    get dialMatch() {
        const digits = this.state.dial.replace(/[^\d+]/g, "");
        if (!digits) {
            return "";
        }
        const row = (this.voip.directory || []).find((r) => r.number === digits);
        if (row) {
            return `${row.name} · ${row.label || ""}`;
        }
        if (digits.replace(/\D/g, "").length >= 10) {
            return _t("Number outside the company");
        }
        return "";
    }
    get keys() {
        return ["1", "2", "3", "4", "5", "6", "7", "8", "9", "*", "0", "#"];
    }
    whenLabel(date) {
        return whenLabel(date);
    }
    fmt(sec) {
        return fmtHMS(sec);
    }

    // ------------------------------------------------------------------
    // ring mode (same switch as the phone menu)
    // ------------------------------------------------------------------
    get ring() {
        const data = this.voip.pbx || {};
        const modes = data.ring_modes || [];
        if (!modes.length) {
            return false;
        }
        const current = modes.find((m) => m[0] === data.ring_mode) || modes[0];
        return {mode: current[0], label: current[1], modes};
    }
    toggleRing() {
        this.state.ringOpen = !this.state.ringOpen;
    }
    async setRing(mode) {
        this.state.ringOpen = false;
        try {
            const data = await this.orm.call("res.users", "pbx_set_ring_mode", [mode]);
            this.voip.pbx = data;
        } catch (error) {
            this.notification.add((error.data && error.data.message) || _t("Could not save."), {
                type: "danger",
            });
        }
    }

    // ------------------------------------------------------------------
    // actions
    // ------------------------------------------------------------------
    call(number) {
        const num = String(number || "").trim();
        if (!num) {
            this.notification.add(_t("No phone number for this contact."), {type: "warning"});
            return;
        }
        this.state.sheet = false;
        return this.agent.call({number: num});
    }
    callDial() {
        return this.call(this.state.dial);
    }
    press(key) {
        if (this.state.dial.length < 16) {
            this.state.dial += key;
        }
    }
    backspace() {
        this.state.dial = this.state.dial.slice(0, -1);
    }
    async openPerson(row, {keepSheet = false} = {}) {
        const data = await this.orm.call("pbx.telephony.my.phone", "get_person", [], {
            partner_id: row.partner_id || false,
            number: row.number || "",
        });
        const sel = data && data.name ? data : {name: row.name, number: row.number, calls: []};
        if (row.lead_id) {
            // a lead row: the Lead button opens that lead
            sel.lead_id = row.lead_id;
            sel.lead_name = sel.lead_name || row.company || row.name;
        }
        this.state.sel = sel;
        if (!keepSheet) {
            this.state.sheet = this.isMobile;
        }
    }
    closeSheet() {
        this.state.sheet = false;
    }
    async markDone(row) {
        if (row.activity) {
            await this.orm.call("pbx.telephony.my.phone", "done_activity", [row.activity.id]);
            await this.loadSummary();
        } else if (row.retry) {
            this.state.hidden = [...this.state.hidden, row.number];
            this._saveHidden();
        }
    }
    async play(call) {
        const action = await this.orm.call("voip.call", "action_pbx_play_recording", [[call.id]]);
        return this.action.doAction(action);
    }
    lastPlayable(person) {
        return ((person && person.calls) || []).find((c) => c.can_play);
    }
    whatsapp(number) {
        const wa = whatsappNumber(number);
        if (!wa) {
            this.notification.add(_t("This number cannot be used for WhatsApp."), {type: "warning"});
            return;
        }
        browser.open(`https://wa.me/${wa}`, "_blank");
    }
    openRecord(model, id) {
        return this.action.doAction({
            type: "ir.actions.act_window",
            res_model: model,
            res_id: id,
            views: [[false, "form"]],
        });
    }

    // retry rows hidden for today (per browser; a convenience only)
    get _hiddenKey() {
        return `pbx_my_phone_hidden_${(this.state.summary && this.state.summary.today) || ""}`;
    }
    _loadHidden() {
        try {
            this.state.hidden = JSON.parse(browser.localStorage.getItem(this._hiddenKey) || "[]");
        } catch {
            this.state.hidden = [];
        }
    }
    _saveHidden() {
        try {
            browser.localStorage.setItem(this._hiddenKey, JSON.stringify(this.state.hidden));
        } catch {
            // private mode or blocked storage: the row comes back on reload
        }
    }
}

registry.category("actions").add("pbx_telephony.my_phone", PbxMyPhone);
