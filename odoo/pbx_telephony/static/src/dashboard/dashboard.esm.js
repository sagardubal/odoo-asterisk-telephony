/*
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

    Telephony dashboard (client action). Data comes from
    pbx.telephony.report.get_dashboard, read as the current user, so agents
    see their own numbers and managers everything.

    "Yesterday"; crossfilter - a click on a
    chart element or a table row filters the whole page (chips, removable,
    combinable); drill down - "Open calls" opens exactly the calls behind the
    page, the row icons open one row's calls, the tiles their own list.
*/
import {Component, onWillStart, useState} from "@odoo/owl";
import {dashboardPeriods, fmtHMS} from "../utils/utils.esm";
import {PbxChart} from "./chart.esm";
import {_t} from "@web/core/l10n/translation";
import {loadBundle} from "@web/core/assets";
import {registry} from "@web/core/registry";
import {useService} from "@web/core/utils/hooks";

export class PbxTelephonyDashboard extends Component {
    static template = "pbx_telephony.Dashboard";
    static props = ["*"];
    static components = {PbxChart};

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.state = useState({period: "today", data: null, loading: true, filters: {}});
        this.periods = dashboardPeriods();
        onWillStart(async () => {
            await loadBundle("web.chartjs_lib");
            await this.load();
        });
    }
    async load() {
        this.state.loading = true;
        this.state.data = await this.orm.call("pbx.telephony.report", "get_dashboard", [
            this.state.period,
            false,
            this.filterValues,
        ]);
        this.state.loading = false;
    }
    setPeriod(period) {
        this.state.period = period;
        delete this.state.filters.date; // a picked day belongs to the old period
        this.load();
    }
    // ------------------------------------------------------------------
    // crossfilter
    // ------------------------------------------------------------------
    get filterValues() {
        const out = {};
        for (const [key, f] of Object.entries(this.state.filters)) {
            if (key === "date") {
                out.date_from = f.value.from;
                out.date_to = f.value.to;
            } else {
                out[key] = f.value;
            }
        }
        return out;
    }
    get chips() {
        return Object.entries(this.state.filters).map(([key, f]) => ({key, label: f.label}));
    }
    addFilters(items) {
        for (const [key, value, label] of items) {
            this.state.filters[key] = {value, label};
        }
        this.load();
    }
    removeFilter(key) {
        delete this.state.filters[key];
        this.load();
    }
    clearFilters() {
        this.state.filters = {};
        this.load();
    }
    get kindLabels() {
        return {
            in_answered: _t("Incoming answered"),
            in_missed: _t("Incoming missed"),
            inbound: _t("Incoming"),
            outbound: _t("Outgoing"),
            internal: _t("Internal"),
        };
    }
    kindFilter(kind) {
        return ["kind", kind, this.kindLabels[kind]];
    }
    get totalCalls() {
        const k = this.state.data.kpis;
        return k.inbound + k.outbound + k.internal;
    }
    fmtSeconds(sec) {
        return fmtHMS(sec);
    }
    get tiles() {
        const k = this.state.data.kpis;
        return [
            {label: _t("Inbound"), value: k.inbound},
            {label: _t("Outbound"), value: k.outbound},
            {label: _t("Answered %"), value: `${k.answered_pct}%`},
            {label: _t("Missed"), value: k.missed, warn: k.missed > 0, filter: "missed"},
            {
                label: _t("Not called back"),
                value: k.not_called_back,
                warn: k.not_called_back > 0,
                filter: "not_called_back",
            },
            {label: _t("Called back < 1 h"), value: k.callback_1h},
            {label: _t("Called back same day"), value: k.callback_same_day},
            {label: _t("Avg speed of answer"), value: this.fmtSeconds(k.avg_ring)},
            {label: _t("Avg talk time"), value: this.fmtSeconds(k.avg_talk)},
            {label: _t("After-hours inbound"), value: k.after_hours, filter: "after_hours"},
            {label: _t("Internal"), value: k.internal},
        ];
    }
    // ------------------------------------------------------------------
    // charts: click a bar / slice to open those calls
    // ------------------------------------------------------------------
    get colors() {
        return {
            answered: "#28a745",
            missed: "#dc3545",
            outbound: "#017e84",
            internal: "#adb5bd",
            inbound: "#714b67",
        };
    }
    get trendChart() {
        const ch = this.state.data.charts;
        const c = this.colors;
        const ds = (label, key, color) => ({
            label,
            data: ch.trend.map((b) => b[key]),
            backgroundColor: color,
            stack: "calls",
        });
        return {
            type: "bar",
            data: {
                labels: ch.trend.map((b) => b.label),
                datasets: [
                    ds(_t("Incoming answered"), "in_answered", c.answered),
                    ds(_t("Incoming missed"), "in_missed", c.missed),
                    ds(_t("Outgoing"), "outbound", c.outbound),
                    ds(_t("Internal"), "internal", c.internal),
                ],
            },
            options: {
                scales: {x: {stacked: true}, y: {stacked: true, ticks: {precision: 0}}},
                plugins: {legend: {position: "bottom"}},
            },
        };
    }
    onTrendClick(index, datasetIndex) {
        // a day (or an hour) and the kind of call clicked
        const b = this.state.data.charts.trend[index];
        const kinds = ["in_answered", "in_missed", "outbound", "internal"];
        const items = [["date", {from: b.start, to: b.end}, b.label]];
        if (kinds[datasetIndex]) {
            items.push(this.kindFilter(kinds[datasetIndex]));
        }
        this.addFilters(items);
    }
    onHourClick(index, datasetIndex) {
        const h = this.state.data.charts.hours[index];
        const items = [["hour", h.hour, `${h.label}:00 - ${h.label}:59`]];
        const kinds = ["inbound", "outbound"];
        if (kinds[datasetIndex]) {
            items.push(this.kindFilter(kinds[datasetIndex]));
        }
        this.addFilters(items);
    }
    get hoursChart() {
        const h = this.state.data.charts.hours;
        const c = this.colors;
        return {
            type: "bar",
            data: {
                labels: h.map((x) => x.label),
                datasets: [
                    {label: _t("Incoming"), data: h.map((x) => x.inbound), backgroundColor: c.inbound},
                    {label: _t("Outgoing"), data: h.map((x) => x.outbound), backgroundColor: c.outbound},
                ],
            },
            options: {
                scales: {y: {ticks: {precision: 0}}},
                plugins: {legend: {position: "bottom"}},
            },
        };
    }
    get resultsChart() {
        const r = this.state.data.charts.results;
        const palette = {
            answered: "#28a745",
            missed: "#dc3545",
            busy: "#fd7e14",
            failed: "#6c757d",
            voicemail: "#6f42c1",
            other: "#ced4da",
        };
        return {
            type: "doughnut",
            data: {
                labels: r.map((x) => x.label),
                datasets: [
                    {
                        data: r.map((x) => x.calls),
                        backgroundColor: r.map((x) => palette[x.key] || palette.other),
                    },
                ],
            },
            options: {plugins: {legend: {position: "right"}}, cutout: "60%"},
        };
    }
    onResultClick(index) {
        const r = this.state.data.charts.results[index];
        this.addFilters([["disposition", r.key, r.label]]);
    }
    get departmentsChart() {
        const t = this.state.data.departments;
        const c = this.colors;
        return {
            type: "bar",
            data: {
                labels: t.map((x) => x.name),
                datasets: [
                    {label: _t("Incoming"), data: t.map((x) => x.inbound), backgroundColor: c.inbound, stack: "t"},
                    {label: _t("Outgoing"), data: t.map((x) => x.outbound), backgroundColor: c.outbound, stack: "t"},
                    {label: _t("Internal"), data: t.map((x) => x.internal), backgroundColor: c.internal, stack: "t"},
                ],
            },
            options: {
                indexAxis: "y",
                scales: {x: {stacked: true, ticks: {precision: 0}}, y: {stacked: true}},
                plugins: {legend: {position: "bottom"}},
            },
        };
    }
    onDepartmentClick(index, datasetIndex) {
        const dept = this.state.data.departments[index];
        const items = [this.departmentFilter(dept)];
        const kinds = ["inbound", "outbound", "internal"];
        if (kinds[datasetIndex]) {
            items.push(this.kindFilter(kinds[datasetIndex]));
        }
        this.addFilters(items);
    }
    departmentFilter(dept) {
        return ["department_id", dept.department_id || 0, dept.name];
    }
    get topAgents() {
        return [...this.state.data.agents].sort((a, b) => b.talk - a.talk).slice(0, 10);
    }
    get agentsChart() {
        const a = this.topAgents;
        return {
            type: "bar",
            data: {
                labels: a.map((x) => x.name),
                datasets: [
                    {
                        label: _t("Talk time (min)"),
                        data: a.map((x) => Math.round((x.talk || 0) / 6) / 10),
                        backgroundColor: this.colors.answered,
                    },
                ],
            },
            options: {indexAxis: "y", plugins: {legend: {display: false}}},
        };
    }
    onAgentClick(index) {
        const a = this.topAgents[index];
        this.addFilters([["user_id", a.user_id, a.name]]);
    }
    // table rows: a click filters, the icon opens that row's calls
    filterRow(key, value, label) {
        this.addFilters([[key, value, label]]);
    }

    openCalls(filter, extraDomain = []) {
        const context = {
            list_view_ref: "pbx_telephony.voip_call_pbx_view_list",
            form_view_ref: "pbx_telephony.voip_call_pbx_view_form",
            search_view_ref: "pbx_telephony.voip_call_pbx_view_search",
        };
        if (filter) {
            context[`search_default_${filter}`] = 1;
        }
        this.action.doAction({
            type: "ir.actions.act_window",
            name: _t("Calls"),
            res_model: "voip.call",
            views: [
                [false, "list"],
                [false, "form"],
            ],
            // exactly the calls behind the page (period + crossfilters)
            domain: [...this.state.data.domain, ...extraDomain],
            context,
        });
    }
}

registry.category("actions").add("pbx_telephony.dashboard", PbxTelephonyDashboard);
