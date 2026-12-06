/*
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

    Live phone board (Telephony > Phone Board, managers). Live call
    timers tick every second; with the "Listen in to live calls" right, each
    call in progress can be listened to / whispered on / joined from one of
    your own phones (the PBX rings it, ChanSpy connects it; logged). Data from
    pbx.telephony.extension.pbx_phone_board(): the connector's /pbx/status,
    cached by Odoo for 10 s, joined with the extensions. Refreshes every 10 s
    while the screen is open.

    Opens on "Online" and groups by device
    type (analog desk, IP phone, mobile app, Odoo phone); "Category" is still
    one click away.
*/
import {Component, onWillStart, onWillUnmount, useState} from "@odoo/owl";
import {_t} from "@web/core/l10n/translation";
import {registry} from "@web/core/registry";
import {useService} from "@web/core/utils/hooks";

export const REFRESH_MS = 10000;

// device type groups, in this order
export const KIND_GROUPS = {
    fxs: [1, _t("Analog desk phones")],
    analog: [2, _t("Analog (Matrix)")],
    desk: [3, _t("IP / VoIP phones")],
    softphone: [4, _t("Mobile app (Linphone)")],
    browser: [5, _t("Odoo browser phones")],
    virtual: [6, _t("Virtual (voicemail, queues...)")],
};

export class PbxPhoneBoard extends Component {
    static template = "pbx_telephony.PhoneBoard";
    static props = ["*"];

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.state = useState({
            data: null,
            loading: true,
            error: "",
            filter: "online",
            groupBy: "kind",
            search: "",
            // live call timers tick between refreshes; listen-in device
            now: Date.now(),
            loadedAt: Date.now(),
            listenOn: "",
        });
        this.notification = useService("notification");
        onWillStart(() => this.load());
        this.ticker = setInterval(() => (this.state.now = Date.now()), 1000);
        onWillUnmount(() => clearInterval(this.ticker));
        this.timer = setInterval(() => {
            if (!document.hidden) {
                this.load();
            }
        }, REFRESH_MS);
        onWillUnmount(() => clearInterval(this.timer));
    }
    async load() {
        try {
            this.state.data = await this.orm.silent.call(
                "pbx.telephony.extension",
                "pbx_phone_board",
                []
            );
            this.state.error = "";
            this.state.loadedAt = Date.now();
            const devices = this.state.data.listen_devices || [];
            if (!devices.some((d) => d.number === this.state.listenOn)) {
                this.state.listenOn = devices.length ? devices[0].number : "";
            }
        } catch (error) {
            this.state.error = (error.data && error.data.message) || _t("Could not load the board.");
        } finally {
            this.state.loading = false;
        }
    }
    get filters() {
        return [
            ["all", _t("All")],
            ["online", _t("Online")],
            ["offline", _t("Offline")],
            ["calls", _t("On a call")],
        ];
    }
    get groups() {
        const data = this.state.data;
        if (!data) {
            return [];
        }
        const q = this.state.search.trim().toLowerCase();
        const keep = (row) => {
            if (q && ![row.number, row.name, row.assigned_to].some((x) => (x || "").toLowerCase().includes(q))) {
                return false;
            }
            switch (this.state.filter) {
                case "online":
                    return row.online === true;
                case "offline":
                    return row.online === false && row.enabled;
                case "calls":
                    return row.calls.length > 0;
                default:
                    return true;
            }
        };
        const byKey = {};
        for (const row of data.extensions.filter(keep)) {
            let key = row.category;
            let seq = row.category_seq;
            if (this.state.groupBy === "kind") {
                [seq, key] = KIND_GROUPS[row.kind] || [99, row.kind || _t("Other")];
            }
            const g = (byKey[key] = byKey[key] || {name: key, seq, rows: []});
            g.rows.push(row);
        }
        return Object.values(byKey).sort((a, b) => a.seq - b.seq || a.name.localeCompare(b.name));
    }
    get counts() {
        const rows = (this.state.data && this.state.data.extensions) || [];
        return {
            online: rows.filter((r) => r.online === true).length,
            offline: rows.filter((r) => r.online === false && r.enabled).length,
            calls: rows.filter((r) => r.calls.length).length,
        };
    }
    /** Seconds on the call now: the PBX's duration at the last refresh plus the time since. */
    liveSeconds(call) {
        return (call.duration || 0) + Math.max(0, (this.state.now - this.state.loadedAt) / 1000);
    }
    async listen(row, call, mode) {
        if (!this.state.listenOn) {
            this.notification.add(_t("You have no phone to listen on (no Phone User)."), {type: "warning"});
            return;
        }
        try {
            await this.orm.call("pbx.telephony.extension", "pbx_phone_board_listen", [
                call.channel,
                mode,
                this.state.listenOn,
            ]);
            this.notification.add(
                _t("Ringing your phone %s: answer it to %s %s's call.", this.state.listenOn,
                    {listen: _t("listen to"), whisper: _t("whisper on"), join: _t("join")}[mode],
                    row.assigned_to || row.name || row.number),
                {type: "success"}
            );
        } catch (error) {
            this.notification.add((error.data && error.data.message) || _t("Could not start listening."), {
                type: "danger",
            });
        }
    }
    fmtDuration(sec) {
        const s = Math.max(0, Math.round(sec || 0));
        const m = Math.floor(s / 60);
        return `${m}:${String(s % 60).padStart(2, "0")}`;
    }
    statusClass(row) {
        if (!row.enabled) {
            return "text-bg-secondary";
        }
        if (row.calls.length) {
            return "text-bg-warning";
        }
        if (row.online === true) {
            return "text-bg-success";
        }
        if (row.online === false) {
            return "text-bg-danger";
        }
        return "text-bg-light";
    }
    statusLabel(row) {
        if (!row.enabled) {
            return _t("disabled");
        }
        if (row.calls.length) {
            return _t("on a call");
        }
        if (row.online === true) {
            return _t("online");
        }
        if (row.online === false) {
            return _t("offline");
        }
        return _t("unknown");
    }
    setFilter(f) {
        this.state.filter = f;
    }
    get groupings() {
        return [
            ["kind", _t("Device type")],
            ["category", _t("Category")],
        ];
    }
    setGroupBy(g) {
        this.state.groupBy = g;
    }
    openExtension(row) {
        this.action.doAction({
            type: "ir.actions.act_window",
            res_model: "pbx.telephony.extension",
            res_id: row.id,
            views: [[false, "form"]],
        });
    }
}

registry.category("actions").add("pbx_telephony.phone_board", PbxPhoneBoard);
