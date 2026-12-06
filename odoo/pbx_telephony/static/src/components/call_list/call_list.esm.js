/*
    Copyright 2025 Dixmit
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
*/

import {Component, onMounted, useState} from "@odoo/owl";
import {_t} from "@web/core/l10n/translation";
import {registry} from "@web/core/registry";
import {useService} from "@web/core/utils/hooks";

export class CallList extends Component {
    setup() {
        super.setup();
        this.voip = useState(useService("voip_oca"));
        this.agent = useService("voip_agent_oca");
        // Local change: filter tabs, longer history, call back from a row
        this.filters = [
            ["all", _t("All")],
            ["missed", _t("Missed")],
            ["incoming", _t("Incoming")],
            ["outgoing", _t("Outgoing")],
        ];
        onMounted(() => this.voip.searchCalls(this.voip.searchValue));
    }

    onClick(call) {
        this.voip.open({call: call});
    }
    onFilter(filter) {
        this.voip.setCallFilter(filter);
    }
    onLoadMore() {
        this.voip.loadMoreCalls();
    }
    onCallBack(call) {
        this.agent.call({number: call.phoneNumber});
    }
}
CallList.props = {records: {type: Array}};
CallList.template = "pbx_telephony.CallList";

registry.category("voip_elements").add("call_list", {
    component: CallList,
    order: 10,
    title: _t("History"),
    input: "calls",
    search: (voip, value) => voip.searchCalls(value),
    call: (voip) => {
        if (voip.calls) {
            voip.open({call: voip.calls[0], partner: voip.calls[0]});
        }
    },
});
