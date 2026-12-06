/*
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

    One Chart.js chart. Chart.js comes from Odoo's own bundle
    (web.chartjs_lib), loaded by the dashboard before the first render.
    props.config = Chart.js {type, data, options}; props.onClick(index,
    datasetIndex) when a bar / slice is clicked.
*/
import {Component, onMounted, onPatched, onWillUnmount, useRef} from "@odoo/owl";

export class PbxChart extends Component {
    static template = "pbx_telephony.Chart";
    static props = {
        config: Object,
        onClick: {type: Function, optional: true},
        height: {type: Number, optional: true},
    };
    static defaultProps = {height: 260};

    setup() {
        this.canvas = useRef("canvas");
        this.chart = null;
        onMounted(() => this.draw());
        onPatched(() => this.draw());
        onWillUnmount(() => this.chart && this.chart.destroy());
    }

    draw() {
        if (this.chart) {
            this.chart.destroy();
        }
        const config = this.props.config;
        const onClick = this.props.onClick;
        this.chart = new window.Chart(this.canvas.el, {
            ...config,
            options: {
                responsive: true,
                maintainAspectRatio: false,
                animation: {duration: 300},
                ...config.options,
                onClick: (event, elements) => {
                    if (onClick && elements.length) {
                        onClick(elements[0].index, elements[0].datasetIndex);
                    }
                },
                onHover: (event, elements) => {
                    event.native.target.style.cursor =
                        onClick && elements.length ? "pointer" : "default";
                },
            },
        });
    }
}
