/*
    Copyright 2025 Dixmit
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
*/
import {Component, onWillStart, onWillUnmount, useState} from "@odoo/owl";
import {registry} from "@web/core/registry";
import {useService} from "@web/core/utils/hooks";

export class VoipOCASystray extends Component {
    setup() {
        this.voip_oca = useState(useService("voip_oca"));
        // Local change: badge = my missed calls not called back (own + my teams'
        // unanswered), refreshed when the server says a call event arrived
        this.orm = useService("orm");
        this.action = useService("action");
        this.busService = useService("bus_service");
        this.state = useState({missed: 0});
        this.onMissedChanged = () => {
            clearTimeout(this._refresh);
            this._refresh = setTimeout(() => this.loadMissed(), 500);
        };
        onWillStart(() => {
            if (this.voip_oca.pbx_id) {
                this.busService.subscribe("pbx_telephony/missed", this.onMissedChanged);
                this.loadMissed();
            }
        });
        onWillUnmount(() => {
            clearTimeout(this._refresh);
            this.busService.unsubscribe("pbx_telephony/missed", this.onMissedChanged);
        });
    }
    async loadMissed() {
        try {
            this.state.missed = await this.orm.silent.call("voip.call", "pbx_missed_count", []);
        } catch {
            this.state.missed = 0;
        }
    }
    onClick() {
        this.voip_oca.handleVoip();
    }
    async onClickMissed() {
        const action = await this.orm.call("voip.call", "pbx_action_missed", []);
        this.action.doAction(action);
    }
}
VoipOCASystray.props = {};
VoipOCASystray.template = "pbx_telephony.VoipOCASystray";
registry.category("systray").add("voip_systray_oca", {Component: VoipOCASystray});
