/*
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

    Systray menu: where my calls ring (at office / away: Odoo or
    app then mobile / mobile only / do not disturb), "forward missed customer
    calls to my mobile" toggle and caller-ID (DID) switcher.
    Every DID switch asks for a reason and is logged server side.
*/
import {Component, useState} from "@odoo/owl";
import {Dropdown} from "@web/core/dropdown/dropdown";
import {_t} from "@web/core/l10n/translation";
import {registry} from "@web/core/registry";
import {useService} from "@web/core/utils/hooks";

export class PbxPhoneMenu extends Component {
    static components = {Dropdown};
    static props = {};
    static template = "pbx_telephony.PhoneMenu";

    setup() {
        this.voip = useState(useService("voip_oca"));
        this.orm = useService("orm");
        this.notification = useService("notification");
        this.action = useService("action");
        this.state = useState({
            data: this.voip.pbx || {pool: []},
            pendingDidId: false,
            reason: "",
            busy: false,
        });
    }
    get visible() {
        return Boolean(this.voip.pbx_id);
    }
    get currentDid() {
        return this.state.data.pool.find(
            (did) => did.id === this.state.data.current_did_id
        );
    }
    async _call(method, args) {
        this.state.busy = true;
        try {
            this.state.data = await this.orm.call("res.users", method, args);
            this.voip.pbx = this.state.data;
            return true;
        } catch (error) {
            this.notification.add(
                (error.data && error.data.message) || _t("Could not save."),
                {type: "danger"}
            );
            return false;
        } finally {
            this.state.busy = false;
        }
    }
    get ringIcon() {
        const mode = this.state.data.ring_mode;
        return {away: "fa-laptop", mobile: "fa-mobile", dnd: "fa-bell-slash"}[mode] || "fa-mobile";
    }
    async onRingMode(mode) {
        const ok = await this._call("pbx_set_ring_mode", [mode]);
        if (ok) {
            const label = (this.state.data.ring_modes.find((m) => m[0] === mode) || [, mode])[1];
            this.notification.add(_t("Your calls: %s", label), {type: "success"});
        } else {
            this.state.data = {...this.state.data}; // put the radio back
        }
    }
    async onToggleForward(ev) {
        const ok = await this._call("pbx_set_forward_to_mobile", [ev.target.checked]);
        if (!ok) {
            ev.target.checked = this.state.data.forward_to_mobile;
        }
    }
    onPickDid(did) {
        if (!did.outbound_allowed || did.id === this.state.data.current_did_id) {
            return;
        }
        this.state.pendingDidId = did.id;
        this.state.reason = "";
    }
    openDashboard() {
        this.action.doAction("pbx_telephony.action_pbx_telephony_dashboard");
    }
    openMissed() {
        this.action.doAction("pbx_telephony.voip_call_pbx_action_missed");
    }
    cancelSwitch() {
        this.state.pendingDidId = false;
        this.state.reason = "";
    }
    async confirmSwitch() {
        if (!this.state.reason.trim()) {
            this.notification.add(_t("Please give a reason."), {type: "warning"});
            return;
        }
        const ok = await this._call("pbx_switch_outbound_did", [
            this.state.pendingDidId,
            this.state.reason,
        ]);
        if (ok) {
            this.cancelSwitch();
        }
    }
}

registry
    .category("systray")
    .add("pbx_telephony.PhoneMenu", {Component: PbxPhoneMenu}, {sequence: 99});
