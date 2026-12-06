/*
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

    Small SVG Sankey: nodes in columns, links as bands whose
    width is the number of calls. Odoo's Chart.js has no Sankey, so this is
    drawn directly. props.data = {nodes: [{id, label, column, value, tone}],
    links: [{source, target, value}]}; onNodeClick(nodeId).
*/
import {Component, onMounted, onWillUnmount, useRef, useState} from "@odoo/owl";

const TONES = {good: "#2e9e5b", bad: "#e5484d", warn: "#e09b19", neutral: "#2f6fdf"};
const NODE_W = 14;
const GAP = 14;
const PAD = 8;
const LABEL_W = 170;

export function layoutSankey(data, width, height) {
    const nodes = data.nodes.map((n) => ({...n}));
    const byId = Object.fromEntries(nodes.map((n) => [n.id, n]));
    const cols = Math.max(1, ...nodes.map((n) => n.column + 1));
    const inner = Math.max(width - LABEL_W - PAD * 2 - NODE_W, 100);
    const colX = (c) => PAD + (cols > 1 ? (c * inner) / (cols - 1) : 0);
    const columns = [];
    for (const n of nodes) {
        (columns[n.column] = columns[n.column] || []).push(n);
    }
    const scale = Math.min(
        ...columns.filter(Boolean).map((col) => {
            const total = col.reduce((s, n) => s + n.value, 0);
            return (height - PAD * 2 - GAP * (col.length - 1)) / Math.max(total, 1);
        })
    );
    for (const col of columns.filter(Boolean)) {
        let y = PAD;
        for (const n of col) {
            n.x = colX(n.column);
            n.y = y;
            n.h = Math.max(n.value * scale, 2);
            n.out = 0;
            n.in = 0;
            y += n.h + GAP;
        }
    }
    const links = data.links
        .filter((l) => byId[l.source] && byId[l.target] && l.value > 0)
        .map((l) => ({...l, s: byId[l.source], t: byId[l.target]}))
        .sort((a, b) => a.s.y - b.s.y || a.t.y - b.t.y);
    for (const l of links) {
        const w = Math.max(l.value * scale, 1);
        const x0 = l.s.x + NODE_W;
        const x1 = l.t.x;
        const sy = l.s.y + l.s.out;
        const ty = l.t.y + l.t.in;
        l.s.out += w;
        l.t.in += w;
        const xm = (x0 + x1) / 2;
        l.path = `M${x0},${sy} C${xm},${sy} ${xm},${ty} ${x1},${ty} L${x1},${ty + w} C${xm},${ty + w} ${xm},${sy + w} ${x0},${sy + w} Z`;
        l.color = TONES[l.t.tone] || TONES.neutral;
    }
    const first = columns[0] ? columns[0].reduce((s, n) => s + n.value, 0) : 0;
    for (const n of nodes) {
        n.color = TONES[n.tone] || TONES.neutral;
        n.pct = first ? Math.round((100 * n.value) / first) : 0;
        n.labelX = n.x + NODE_W + 6;
    }
    return {nodes, links};
}

export class PbxSankey extends Component {
    static template = "pbx_telephony.Sankey";
    static props = {data: Object, height: {type: Number, optional: true}, onNodeClick: {type: Function, optional: true}};

    setup() {
        this.root = useRef("root");
        this.state = useState({width: 700, tip: null});
        onMounted(() => {
            this.resize = () => this.measure();
            window.addEventListener("resize", this.resize);
            this.measure();
        });
        onWillUnmount(() => window.removeEventListener("resize", this.resize));
    }
    measure() {
        if (this.root.el) {
            this.state.width = Math.max(this.root.el.clientWidth, 320);
        }
    }
    get height() {
        return this.props.height || 320;
    }
    get layout() {
        return layoutSankey(this.props.data, this.state.width, this.height);
    }
    click(node) {
        if (this.props.onNodeClick) {
            this.props.onNodeClick(node.id);
        }
    }
    showTip(ev, link) {
        const box = this.root.el.getBoundingClientRect();
        this.state.tip = {
            left: ev.clientX - box.left + 12,
            top: ev.clientY - box.top + 12,
            text: `${link.s.label} → ${link.t.label}: ${link.value}`,
        };
    }
    hideTip() {
        this.state.tip = null;
    }
}
