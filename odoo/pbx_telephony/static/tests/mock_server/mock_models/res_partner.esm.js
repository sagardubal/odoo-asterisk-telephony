/*
    Copyright 2025 Dixmit
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
*/
import {mailModels} from "@mail/../tests/mail_test_helpers";

export class ResPartner extends mailModels.ResPartner {
    format_partner() {
        return {
            id: this[0].id,
            type: "partner",
            displayName: this[0].display_name,
            email: this[0].email,
            landlineNumber: this[0].phone,
            mobileNumber: this[0].mobile,
            name: this[0].name,
        };
    }
    /* Local change: every FreePBX number for the Contacts tab */
    pbx_phone_directory() {
        return [
            {number: "117", name: "Grace & Erin & Fiona", label: "Shared desk", kind: "desk",
             status: "online", people: "Grace Sample, Erin Sample"},
            {number: "139", name: "Alice Example", label: "Desk", kind: "desk",
             status: "offline", people: ""},
            {number: "401", name: "Sales", label: "Team", kind: "team", status: "unknown",
             people: ""},
            {number: "800", name: "Conference room", label: "Conference", kind: "conference",
             status: "unknown", people: ""},
        ];
    }
    voip_get_contacts() {
        return this.search(["|", ["phone", "!=", false], ["mobile", "!=", false]]).map(
            (contact) => {
                return this.browse(contact).format_partner();
            }
        );
    }
}
