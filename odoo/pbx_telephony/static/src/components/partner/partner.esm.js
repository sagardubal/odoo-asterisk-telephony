/*
    Copyright 2025 Dixmit
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
*/

import {Component} from "@odoo/owl";
import {_t} from "@web/core/l10n/translation";
import {useService} from "@web/core/utils/hooks";

export class Partner extends Component {
    setup() {
        super.setup();
        this.action = useService("action");
        this.voip = useService("voip_oca");
        this.agent = useService("voip_agent_oca");
        this.store = useService("mail.store");
    }
    get phoneNumber() {
        return (
            this.props.call.phoneNumber ||
            this.props.partner.mobileNumber ||
            this.props.partner.landlineNumber
        );
    }
    get model() {
        if (this.props.activity && this.props.activity.res_model) {
            return this.props.activity.res_model;
        }
        return "res.partner";
    }
    get resId() {
        // Local change: the activity's document (res_id), not the activity itself
        if (this.props.activity && this.props.activity.res_id) {
            return this.props.activity.res_id;
        }
        return this.props.partner?.id || false;
    }
    onClose() {
        this.voip.call = false;
        this.voip.activity = false;
        this.voip.partner = false;
    }
    onOpenDocument() {
        this.action.doAction({
            type: "ir.actions.act_window",
            res_model: this.model,
            views: [[false, "form"]],
            target: "new",
            res_id: this.resId,
        });
    }
    onEmailClick() {
        // Local change: Odoo 18's composer crashes ("Unexpected end of JSON input")
        // when opened without a record, e.g. a call with no linked contact
        if (!this.resId) {
            this.env.services.notification.add(
                _t("Link this call to a contact first, then send the email."),
                {type: "warning"}
            );
            return;
        }
        this.action.doAction({
            type: "ir.actions.act_window",
            res_model: "mail.compose.message",
            views: [[false, "form"]],
            target: "new",
            context: {
                default_model: this.model,
                default_res_ids: [this.resId],
                default_partner_ids: this.props.partner?.id ? [this.props.partner.id] : [],
                default_composition_mode: "comment",
                default_use_template: true,
                default_subject: "Comment",
            },
        });
    }
    onOpenPartnerClick() {
        this.action.doAction({
            type: "ir.actions.act_window",
            res_model: "res.partner",
            views: [[false, "form"]],
            res_id: this.props.partner.id,
            target: "new",
        });
    }
    onNewPartnerClick() {
        this.action.doAction({
            type: "ir.actions.act_window",
            res_model: "res.partner",
            views: [[false, "form"]],
            target: "new",
            context: {
                default_phone: this.phoneNumber,
            },
        });
    }
    onScheduleActivity() {
        this.action.doAction({
            type: "ir.actions.act_window",
            res_model: "mail.activity",
            views: [[false, "form"]],
            target: "new",
            context: {
                default_res_id: this.resId,
                default_res_model: this.model,
            },
        });
    }
    onCall() {
        this.agent.call({number: this.phoneNumber, partner: this.props.partner});
    }
    async onMarkAsDone() {
        const thread = this.store.Thread.insert({
            model: this.props.activity.res_model,
            id: this.props.activity.res_id,
        });
        await this.props.activity.markAsDone();
        await thread.fetchData(["activities"]);
        await this.store.fetchData({systray_get_activities: true});
        this.voip.call = false;
        this.voip.activity = false;
        this.voip.partner = false;
    }
    async onEdit() {
        await this.props.activity.edit();
    }
    async onDelete() {
        await this.props.activity.delete();
        await this.env.services.orm.unlink("mail.activity", [this.props.activity.id]);
        this.voip.call = false;
        this.voip.activity = false;
        this.voip.partner = false;
    }
}
Partner.props = {
    partner: {type: Object},
    activity: {type: Object, optional: true},
    call: {type: Object, optional: true},
};
Partner.template = "pbx_telephony.Partner";
