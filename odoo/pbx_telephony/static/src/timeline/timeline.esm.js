/*
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

    Call timeline (client action): every call
    of every Phone User as a bar in time, rows grouped by department, coloured
    incoming / outgoing / missed / busy / not answered. The light part of a bar
    is ringing, the solid part talking. Zoom: ctrl + wheel (trackpad pinch) or
    the buttons; pan: drag or wheel. Data: pbx.telephony.report.get_timeline.
*/
import {Component, onMounted, onWillStart, onWillUnmount, useRef, useState} from "@odoo/owl";
import {_t} from "@web/core/l10n/translation";
import {fmtHMS} from "../utils/utils.esm";
import {registry} from "@web/core/registry";
import {useService} from "@web/core/utils/hooks";

const ROW_H = 26;
const HEAD_H = 28;
const MIN_SPAN = 120; // seconds: the deepest zoom shows two minutes
const STEPS = [60, 300, 900, 1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 86400, 2 * 86400, 7 * 86400];

export const KINDS = [
    {key: "in", label: _t("Incoming"), color: "#2e9e5b"},
    {key: "out", label: _t("Outgoing"), color: "#2f6fdf"},
    {key: "missed", label: _t("Missed"), color: "#e5484d"},
    {key: "busy", label: _t("Busy"), color: "#e09b19"},
    {key: "noans", label: _t("Outgoing, not answered"), color: "#8a94a6"},
];
const COLOR = Object.fromEntries(KINDS.map((k) => [k.key, k.color]));
const LABEL = Object.fromEntries(KINDS.map((k) => [k.key, k.label]));

function isoDate(d) {
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

export function fmtDuration(s) {
    return s ? fmtHMS(s) : "0s";
}

/** Tick step (seconds) giving roughly one label per `px` pixels. */
export function tickStep(span, width, px = 90) {
    const want = (span * px) / Math.max(width, 1);
    return STEPS.find((s) => s >= want) || STEPS[STEPS.length - 1];
}

export class PbxCallTimeline extends Component {
    static template = "pbx_telephony.CallTimeline";
    static props = ["*"];

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.kinds = KINDS;
        this.rowH = ROW_H;
        this.headH = HEAD_H;
        const today = isoDate(new Date());
        this.state = useState({
            dateFrom: today,
            dateTo: today,
            scope: "all",
            hidden: {},
            collapsed: {},
            search: "",
            data: null,
            loading: true,
            v0: 0,
            v1: 1,
            width: 800,
            tip: null,
        });
        this.chartRef = useRef("chart");
        this.drag = null;
        onWillStart(() => this.load());
        onMounted(() => {
            this.resize = () => this.measure();
            window.addEventListener("resize", this.resize);
            this.measure();
        });
        onWillUnmount(() => window.removeEventListener("resize", this.resize));
    }

    // ------------------------------------------------------------------
    // data
    // ------------------------------------------------------------------
    async load() {
        this.state.loading = true;
        const data = await this.orm.call("pbx.telephony.report", "get_timeline", [
            this.state.dateFrom,
            this.state.dateTo,
            this.state.scope,
        ]);
        this.state.data = data;
        this.state.dateFrom = data.date_from;
        this.state.dateTo = data.date_to;
        this.fit();
        this.state.loading = false;
    }
    setDays(offsetFrom, offsetTo = offsetFrom) {
        const day = (n) => {
            const d = new Date();
            d.setDate(d.getDate() + n);
            return isoDate(d);
        };
        this.state.dateFrom = day(offsetFrom);
        this.state.dateTo = day(offsetTo);
        this.load();
    }
    setWeek() {
        const d = new Date();
        const back = (d.getDay() + 6) % 7; // Monday
        this.setDays(-back, 0);
    }
    onDate(field, ev) {
        if (ev.target.value) {
            this.state[field] = ev.target.value;
            this.load();
        }
    }
    setScope(scope) {
        this.state.scope = scope;
        this.load();
    }
    toggleKind(key) {
        this.state.hidden[key] = !this.state.hidden[key];
    }
    toggleDept(id) {
        this.state.collapsed[id] = !this.state.collapsed[id];
    }

    // ------------------------------------------------------------------
    // rows
    // ------------------------------------------------------------------
    get groups() {
        const data = this.state.data;
        if (!data) {
            return [];
        }
        const q = this.state.search.trim().toLowerCase();
        const out = [];
        for (const dept of data.departments) {
            const rows = dept.rows
                .filter((r) => !q || r.name.toLowerCase().includes(q))
                .map((r) => ({...r, shown: r.calls.filter((c) => !this.state.hidden[c[4]])}))
                .filter((r) => r.shown.length);
            if (rows.length) {
                const calls = rows.reduce((n, r) => n + r.shown.length, 0);
                out.push({...dept, rows, calls, collapsed: Boolean(this.state.collapsed[dept.id])});
            }
        }
        return out;
    }
    /** Flat list of rendered lines (department headers and people) with their y. */
    get lines() {
        const out = [];
        let y = 0;
        for (const g of this.groups) {
            out.push({type: "dept", key: `d${g.id}`, group: g, y});
            y += ROW_H;
            if (!g.collapsed) {
                for (const r of g.rows) {
                    out.push({type: "row", key: r.key, row: r, y});
                    y += ROW_H;
                }
            }
        }
        return out;
    }
    get bodyHeight() {
        return Math.max(this.lines.length * ROW_H, ROW_H);
    }
    get counts() {
        const n = Object.fromEntries(KINDS.map((k) => [k.key, 0]));
        for (const d of this.state.data?.departments || []) {
            for (const r of d.rows) {
                for (const c of r.calls) {
                    n[c[4]] += 1;
                }
            }
        }
        return n;
    }

    // ------------------------------------------------------------------
    // time axis, zoom, pan
    // ------------------------------------------------------------------
    measure() {
        const el = this.chartRef.el;
        if (el) {
            this.state.width = Math.max(el.clientWidth, 200);
        }
    }
    fit() {
        const d = this.state.data;
        if (!d) {
            return;
        }
        // whole range, trimmed to the calls (with a margin) when there are any
        let lo = Infinity;
        let hi = -Infinity;
        for (const dept of d.departments) {
            for (const r of dept.rows) {
                for (const c of r.calls) {
                    lo = Math.min(lo, c[1]);
                    hi = Math.max(hi, c[1] + c[2] + c[3]);
                }
            }
        }
        if (lo === Infinity) {
            [lo, hi] = [d.start, d.end];
        }
        const pad = Math.max((hi - lo) * 0.03, 300);
        this.setView(Math.max(d.start, lo - pad), Math.min(d.end, hi + pad));
    }
    workHours() {
        const d = this.state.data;
        if (!d) {
            return;
        }
        // 09:00-19:00 local on the first day of the range
        this.setView(d.start + 9 * 3600, d.start + 19 * 3600);
    }
    setView(v0, v1) {
        const d = this.state.data;
        const min = d ? d.start : v0;
        const max = d ? d.end : v1;
        let span = Math.max(v1 - v0, MIN_SPAN);
        span = Math.min(span, max - min);
        let a = Math.max(min, Math.min(v0, max - span));
        if (!isFinite(a)) {
            a = min;
        }
        this.state.v0 = a;
        this.state.v1 = a + span;
    }
    zoom(factor, centerX = this.state.width / 2) {
        const {v0, v1, width} = this.state;
        const t = v0 + ((v1 - v0) * centerX) / width;
        const span = (v1 - v0) * factor;
        this.setView(t - (span * centerX) / width, t + span - (span * centerX) / width);
    }
    onWheel(ev) {
        ev.preventDefault();
        const rect = this.chartRef.el.getBoundingClientRect();
        const x = ev.clientX - rect.left;
        if (ev.ctrlKey || ev.metaKey) {
            this.zoom(Math.exp(ev.deltaY * 0.01), x);
        } else {
            const delta = Math.abs(ev.deltaX) > Math.abs(ev.deltaY) ? ev.deltaX : 0;
            if (delta) {
                const per = (this.state.v1 - this.state.v0) / this.state.width;
                this.setView(this.state.v0 + delta * per, this.state.v1 + delta * per);
            } else {
                // plain vertical wheel scrolls the rows
                this.chartRef.el.closest(".o_pbx_tl_scroll").scrollTop += ev.deltaY;
            }
        }
    }
    onPointerDown(ev) {
        if (ev.button !== 0) {
            return;
        }
        this.drag = {x: ev.clientX, v0: this.state.v0, v1: this.state.v1, moved: false};
    }
    onPointerMove(ev) {
        if (!this.drag) {
            return;
        }
        if (!ev.buttons) {
            // released outside the chart
            this.drag = null;
            return;
        }
        const dx = ev.clientX - this.drag.x;
        if (!this.drag.moved && Math.abs(dx) > 3) {
            // capture only once it is a drag, so a plain click still opens a bar's call
            this.drag.moved = true;
            this.state.tip = null;
            ev.currentTarget.setPointerCapture(ev.pointerId);
        }
        if (!this.drag.moved) {
            return;
        }
        const per = (this.drag.v1 - this.drag.v0) / this.state.width;
        this.setView(this.drag.v0 - dx * per, this.drag.v1 - dx * per);
    }
    onPointerUp() {
        setTimeout(() => (this.drag = null), 0);
    }
    x(t) {
        return ((t - this.state.v0) * this.state.width) / (this.state.v1 - this.state.v0);
    }
    get ticks() {
        const {v0, v1, width} = this.state;
        const d = this.state.data;
        if (!d) {
            return [];
        }
        const step = tickStep(v1 - v0, width);
        // align on local midnight of the range start
        const first = d.start + Math.ceil((v0 - d.start) / step) * step;
        const out = [];
        const fmt = new Intl.DateTimeFormat(undefined, {
            timeZone: d.tz,
            ...(step >= 86400
                ? {weekday: "short", day: "numeric", month: "short"}
                : {hour: "2-digit", minute: "2-digit"}),
        });
        const dayFmt = new Intl.DateTimeFormat(undefined, {timeZone: d.tz, weekday: "short", day: "numeric"});
        for (let t = first; t <= v1; t += step) {
            const midnight = (t - d.start) % 86400 === 0;
            out.push({
                t,
                x: this.x(t),
                label: midnight && step < 86400 ? dayFmt.format(new Date(t * 1000)) : fmt.format(new Date(t * 1000)),
                major: midnight,
            });
        }
        return out;
    }
    get spanLabel() {
        return fmtDuration(Math.round(this.state.v1 - this.state.v0));
    }
    /** Bars of one row inside the view: ringing part + talking part. */
    bars(row) {
        const {v0, v1} = this.state;
        const out = [];
        for (const c of row.shown) {
            const [id, t, ring, talk, kind] = c;
            const end = t + ring + talk;
            if (end < v0 || t > v1) {
                continue;
            }
            const x0 = this.x(t);
            const xr = this.x(t + ring);
            const x1 = Math.max(this.x(end), x0 + 3);
            out.push({id, kind, color: COLOR[kind], x0, ringW: Math.max(xr - x0, 0), x1, call: c});
        }
        return out;
    }
    showTip(ev, row, call) {
        if (this.drag && this.drag.moved) {
            return;
        }
        const [, t, ring, talk, kind, other] = call;
        const fmt = new Intl.DateTimeFormat(undefined, {
            timeZone: this.state.data.tz,
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
            day: "numeric",
            month: "short",
        });
        const box = this.chartRef.el.closest(".o_pbx_tl").getBoundingClientRect();
        this.state.tip = {
            left: Math.min(ev.clientX - box.left + 14, box.width - 260),
            top: ev.clientY - box.top + 14,
            person: row.name,
            kind: LABEL[kind],
            color: COLOR[kind],
            when: fmt.format(new Date(t * 1000)),
            other,
            ring: fmtDuration(ring),
            talk: fmtDuration(talk),
        };
    }
    hideTip() {
        this.state.tip = null;
    }
    openCall(id) {
        if (this.drag && this.drag.moved) {
            return;
        }
        this.action.doAction({
            type: "ir.actions.act_window",
            res_model: "voip.call",
            res_id: id,
            views: [[false, "form"]],
            context: {form_view_ref: "pbx_telephony.voip_call_pbx_view_form"},
        });
    }
}

registry.category("actions").add("pbx_telephony.call_timeline", PbxCallTimeline);
