/*
    Copyright 2025 Dixmit
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
*/

import {Component, onMounted, useState} from "@odoo/owl";
import {_t} from "@web/core/l10n/translation";
import {directoryStatusClass} from "@pbx_telephony/utils/utils.esm";
import {registry} from "@web/core/registry";
import {useService} from "@web/core/utils/hooks";

export class PartnerList extends Component {
    setup() {
        super.setup();
        this.voip = useState(useService("voip_oca"));
        this.agent = useService("voip_agent_oca");
        this.statusClass = directoryStatusClass;
        onMounted(() => {
            // Local change: every FreePBX number (people, shared desks, 401, 800...)
            // above the customers; the search box filters both
            this.voip.loadDirectory();
            this.voip.searchPartners(this.voip.searchValue);
        });
    }

    get directory() {
        return this.voip.directoryContacts;
    }

    onClick(partner) {
        this.voip.open({partner});
    }

    onCallExtension(row) {
        return this.agent.call({number: row.number});
    }
}
PartnerList.props = {records: {type: Array}};
PartnerList.template = "pbx_telephony.PartnerList";

registry.category("voip_elements").add("partner_list", {
    component: PartnerList,
    order: 20,
    title: _t("Contacts"),
    input: "partners",
    search: (voip, value) => voip.searchPartners(value),
    call: (voip) => {
        if (voip.partners) {
            voip.open({partner: voip.partners[0]});
        }
    },
});
