/*
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

    Call-waiting pop-up: a second call arrives while I am on a call.
    Decline (486) or End current & answer; after 25 s it is declined.
*/
import {Component, onMounted, onWillUnmount, useState} from "@odoo/owl";
import {WAIT_RING_MS} from "../../services/waiting_call.esm";
import {registry} from "@web/core/registry";
import {useService} from "@web/core/utils/hooks";

export class PbxWaitingCall extends Component {
    static template = "pbx_telephony.WaitingCall";
    static props = {};

    setup() {
        this.voip = useState(useService("voip_oca"));
        this.agent = useService("voip_agent_oca");
        this.state = useState({now: Date.now(), busy: false});
        onMounted(() => {
            this.timer = setInterval(() => {
                if (this.voip.waitingCall) {
                    this.state.now = Date.now();
                }
            }, 1000);
        });
        onWillUnmount(() => clearInterval(this.timer));
    }
    get secondsLeft() {
        const w = this.voip.waitingCall;
        if (!w || !w.since) {
            return 0;
        }
        return Math.max(0, Math.round((w.since + WAIT_RING_MS - this.state.now) / 1000));
    }
    onDecline() {
        this.agent.declineWaiting();
    }
    async onAnswer() {
        this.state.busy = true;
        try {
            await this.agent.answerWaiting();
        } finally {
            this.state.busy = false;
        }
    }
}

registry.category("main_components").add("pbx_telephony.WaitingCall", {
    Component: PbxWaitingCall,
});
