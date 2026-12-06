/*
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

    Telecaller dashboard (client action): the
    telecallers' calls counted once each (agent legs / duplicates left out)
    as two Sankey funnels - outbound attempted -> connected -> answered /
    missed -> reached later, inbound received -> answered / missed -> called
    back - plus KPIs and a per-telecaller table. Clicking a box opens exactly
    its calls. Data: pbx.telephony.report.get_telecaller_dashboard.
*/
import {Component, onWillStart, useState} from "@odoo/owl";
import {dashboardPeriods, fmtHMS} from "../utils/utils.esm";
import {PbxSankey} from "./sankey.esm";
import {_t} from "@web/core/l10n/translation";
import {registry} from "@web/core/registry";
import {useService} from "@web/core/utils/hooks";

export class PbxTelecallerDashboard extends Component {
    static template = "pbx_telephony.TelecallerDashboard";
    static props = ["*"];
    static components = {PbxSankey};

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.periods = dashboardPeriods();
        this.state = useState({period: "today", dateFrom: "", dateTo: "", userId: 0, data: null, loading: true});
        onWillStart(() => this.load());
    }
    async load() {
        this.state.loading = true;
        this.state.data = await this.orm.call("pbx.telephony.report", "get_telecaller_dashboard", [
            this.state.period,
            this.state.dateFrom || false,
            this.state.dateTo || false,
            this.state.userId || false,
        ]);
        this.state.loading = false;
    }
    setPeriod(period) {
        this.state.period = period;
        this.load();
    }
    onDate(field, ev) {
        this.state[field] = ev.target.value;
        if (this.state.dateFrom) {
            this.state.period = "custom";
            this.load();
        }
    }
    onUser(ev) {
        this.state.userId = parseInt(ev.target.value) || 0;
        this.load();
    }
    pickUser(id) {
        this.state.userId = this.state.userId === id ? 0 : id;
        this.load();
    }
    fmt(s) {
        return fmtHMS(s);
    }
    openNode(key) {
        const ids = (this.state.data.node_ids || {})[key] || [];
        const node = [...this.state.data.outbound.nodes, ...this.state.data.inbound.nodes].find((n) => n.id === key);
        this.action.doAction({
            type: "ir.actions.act_window",
            name: node ? node.label : _t("Calls"),
            res_model: "voip.call",
            views: [
                [false, "list"],
                [false, "form"],
            ],
            domain: [["id", "in", ids]],
            context: {
                list_view_ref: "pbx_telephony.voip_call_pbx_view_list",
                form_view_ref: "pbx_telephony.voip_call_pbx_view_form",
            },
        });
    }
}

registry.category("actions").add("pbx_telephony.telecaller_dashboard", PbxTelecallerDashboard);
