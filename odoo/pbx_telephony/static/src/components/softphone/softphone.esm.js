/*
    Copyright 2025 Dixmit
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
*/

import {Component, onWillStart, onWillUnmount, useEffect, useRef, useState} from "@odoo/owl";
import {Call} from "@pbx_telephony/components/call/call.esm";
import {Numpad} from "@pbx_telephony/components/numpad/numpad.esm";
import {Partner} from "@pbx_telephony/components/partner/partner.esm";
import {registry} from "@web/core/registry";
import {useDebounced} from "@web/core/utils/timing";
import {useService} from "@web/core/utils/hooks";

export class VoipOCASoftphone extends Component {
    setup() {
        this.voip = useState(useService("voip_oca"));
        this.agent = useService("voip_agent_oca");
        // Local change: dock bottom-right, left of Odoo's chat windows (reactive).
        this.mailStore = useState(useService("mail.store"));
        this.ui = useState(useService("ui"));
        this.searchInput = useRef("searchInput");
        this.onSearchInput = useDebounced(() => {
            this._searchInput(this.searchInput.el.value);
        }, 300);
        onWillStart(() => this._searchInput());
        // keep a phone's screen on during a call - a mobile
        // browser stops the Odoo phone when the screen locks
        useEffect(
            (inCall) => {
                if (inCall) {
                    this._keepScreenOn();
                } else {
                    this._releaseScreen();
                }
            },
            () => [this.voip.inCall]
        );
        onWillUnmount(() => this._releaseScreen());
    }
    async _keepScreenOn() {
        if (this._wakeLock || !navigator.wakeLock) {
            return;
        }
        try {
            this._wakeLock = await navigator.wakeLock.request("screen");
            this._wakeLock.addEventListener("release", () => {
                this._wakeLock = null;
            });
        } catch {
            // not allowed (tab hidden, battery saver): the call still works
            this._wakeLock = null;
        }
    }
    _releaseScreen() {
        if (this._wakeLock) {
            this._wakeLock.release().catch(() => {});
            this._wakeLock = null;
        }
    }
    /**
     * Local change: distance from the right edge so the softphone sits just left of
     * the open chat windows. Mirrors mail's ChatHub layout (chat_hub.xml):
     * window i of n is placed at right = bubbles + (n - i - 1) * (WINDOW +
     * 2 * WINDOW_INBETWEEN), so the first free slot is bubbles + n * that.
     */
    get rightOffset() {
        if (this.ui.isSmall) {
            return 0;
        }
        const hub = this.mailStore.chatHub;
        if (!hub) {
            return 10;
        }
        const opened = hub.compact ? 0 : hub.opened.length;
        const anyChat = opened + hub.folded.length > 0 || hub.compact;
        const bubbles = anyChat ? hub.BUBBLE_START + hub.BUBBLE + hub.BUBBLE_OUTER * 2 : 0;
        const right =
            bubbles + opened * (hub.WINDOW + hub.WINDOW_INBETWEEN * 2) + hub.WINDOW_GAP;
        // Never push the softphone (300px) off the left edge of the screen.
        return Math.max(0, Math.min(right, window.innerWidth - 310));
    }
    get showInput() {
        return Boolean(
            registry.category("voip_elements").get(this.voip.selectedTab).input
        );
    }
    get tabElements() {
        return registry
            .category("voip_elements")
            .getEntries()
            .sort((a, b) => a[1].order - b[1].order);
    }
    get childComponent() {
        const element = registry.category("voip_elements").get(this.voip.selectedTab);
        if (element) {
            return element.component;
        }
        return false;
    }
    get childComponentProps() {
        const props = {};
        const element = registry.category("voip_elements").get(this.voip.selectedTab);
        if (element.input) {
            props.records = this.voip[element.input];
        }
        return props;
    }
    async _searchInput(value) {
        const element = registry.category("voip_elements").get(this.voip.selectedTab);
        if (element && element.search) {
            await element.search(this.voip, value);
        }
    }
    /** Action */
    onClickBar() {
        this.voip.handleFold();
    }
    onCall() {
        if (this.voip.numpadTab && this.voip.numpad.value) {
            return this.agent.call({number: this.voip.numpad.value});
        }
        if (this.voip.call) {
            return this.agent.call({number: this.voip.call.phoneNumber});
        }
        if (this.voip.partner) {
            return this.agent.call({partner: this.voip.number});
        }
        const element = registry.category("voip_elements").get(this.voip.selectedTab);
        return element.call(this.voip);
    }
    onSelectTab(tag) {
        this.voip.selectedTab = tag;
        // Local change: a tab click also leaves the dial pad
        this.voip.numpadTab = false;
        this._searchInput();
    }
    onClosePhone(ev) {
        ev.preventDefault();
        ev.stopPropagation();
        this.voip.handleVoip();
    }
    onOpenNumpad() {
        this.voip.numpadTab = !this.voip.numpadTab;
    }
    /* Local change: call the number of my last outgoing call */
    onRedial() {
        return this.agent.redial();
    }
}

VoipOCASoftphone.components = {Call, Numpad, Partner};
VoipOCASoftphone.props = {};
VoipOCASoftphone.template = "pbx_telephony.VoipOCASoftphone";

registry.category("main_components").add("pbx_telephony.VoipOCASoftphone", {
    Component: VoipOCASoftphone,
});
