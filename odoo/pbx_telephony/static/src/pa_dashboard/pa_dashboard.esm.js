/*
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

    PA / Announcements dashboard. Data comes from
    pbx.pa.device.get_pa_dashboard; refreshes every 30 s.
*/
import {Component, onWillStart, onWillUnmount, useState} from "@odoo/owl";
import {_t} from "@web/core/l10n/translation";
import {registry} from "@web/core/registry";
import {useService} from "@web/core/utils/hooks";

const STATUS = {
    played: {label: _t("Played"), cls: "text-bg-success"},
    failed: {label: _t("Failed"), cls: "text-bg-danger"},
    missed: {label: _t("Missed"), cls: "text-bg-danger"},
    due: {label: _t("Playing now"), cls: "text-bg-info"},
    next: {label: _t("Next"), cls: "text-bg-primary"},
    upcoming: {label: _t("Later"), cls: "text-bg-light border"},
};

export class PbxPaDashboard extends Component {
    static template = "pbx_telephony.PaDashboard";
    static props = ["*"];

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
        this.state = useState({data: null});
        this.status = STATUS;
        onWillStart(() => this.load());
        this.timer = setInterval(() => this.load(), 30000);
        onWillUnmount(() => clearInterval(this.timer));
    }
    async load() {
        this.state.data = await this.orm.call("pbx.pa.device", "get_pa_dashboard", []);
    }
    get tiles() {
        const k = this.state.data.kpis;
        return [
            {label: _t("Players online"), value: `${k.players_online} / ${k.players_total}`,
             warn: k.players_online < k.players_total, model: "pbx.pa.device"},
            {label: _t("Today's schedule"), value: k.today_total, model: "pbx.pa.schedule"},
            {label: _t("Played today"), value: k.plays_today, model: "pbx.pa.log"},
            {label: _t("Failed / missed today"), value: k.failed_today, warn: k.failed_today > 0,
             model: "pbx.pa.log"},
            {label: _t("Waiting Play now"), value: k.pending, model: "pbx.pa.command"},
            {label: _t("Active schedules"), value: k.schedules_active, model: "pbx.pa.schedule"},
            {label: _t("Songs"), value: k.music, model: "pbx.pa.audio"},
        ];
    }
    open(model, resId) {
        const names = {
            "pbx.pa.device": _t("Players"),
            "pbx.pa.schedule": _t("Schedule"),
            "pbx.pa.log": _t("Play log"),
            "pbx.pa.command": _t("Play now history"),
            "pbx.pa.audio": _t("Audio library"),
        };
        this.action.doAction({
            type: "ir.actions.act_window",
            name: names[model],
            res_model: model,
            res_id: resId || false,
            views: resId ? [[false, "form"]] : [[false, "list"], [false, "form"]],
            target: "current",
        });
    }
    async callAction(model, method, ids) {
        const res = await this.orm.call(model, method, [ids]);
        if (res && typeof res === "object") {
            await this.action.doAction(res, {onClose: () => this.load()});
        } else {
            this.notification.add(_t("Sent to the player."), {type: "success"});
        }
        await this.load();
    }
}

registry.category("actions").add("pbx_telephony.pa_dashboard", PbxPaDashboard);
