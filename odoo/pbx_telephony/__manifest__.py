# Copyright 2025 Dixmit
# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

{
    "name": "PBX Telephony",
    "summary": "WebRTC softphone (from OCA voip_oca) + CRM sticky-agent call routing "
    "for an Asterisk / FreePBX PBX",
    "version": "18.0.1.0.0",
    "author": "Sagar Dubal, Dixmit, Odoo Community Association (OCA)",
    "website": "https://github.com/sagardubal/odoo-asterisk-telephony",
    "license": "AGPL-3",
    "category": "Productivity/VOIP",
    # voip: Odoo Enterprise softphone. voip_oca: the OCA module this one is
    # derived from (both define the same models, never co-install).
    "excludes": ["voip", "voip_oca"],
    "depends": ["mail", "sales_team", "hr", "crm", "web"],
    "data": [
        "security/pbx_telephony_security.xml",
        "security/ir.model.access.csv",
        "data/ir_config_parameter.xml",
        "data/ir_cron.xml",
        "data/pbx_telephony_data.xml",
        "data/extension_category_data.xml",
        "views/res_company.xml",
        "views/res_users.xml",
        "views/res_users_pbx.xml",
        "views/voip_call.xml",
        "views/voip_pbx.xml",
        "views/voip_call_report.xml",
        "views/pbx_telephony_messaging.xml",
        "views/pbx_telephony_device.xml",
        "views/pbx_telephony_did.xml",
        "views/pbx_telephony_trunk.xml",
        "data/pbx_telephony_trunk_data.xml",
        "views/pbx_telephony_affinity.xml",
        "views/crm_team.xml",
        "views/pbx_telephony_api_key.xml",
        "views/res_config_settings.xml",
        "wizards/admin_wizards.xml",
        "views/pbx_telephony_extension.xml",
        "views/pbx_telephony_person.xml",
        "views/pbx_telephony_gateway.xml",
        "views/pbx_telephony_login_failure.xml",
        "wizards/directory_wizard.xml",
        "report/linphone_setup.xml",
        "data/mail_template.xml",
        "wizards/did_state_wizard.xml",
        "wizards/reassign_wizard.xml",
        "wizards/set_owner_wizard.xml",
        "views/menus.xml",
        # My Phone (18.0.7.0.0)
        "views/my_phone.xml",
        # PA / Announcements (18.0.5.2.0)
        "data/pbx_pa_cron.xml",
        "views/pbx_pa_audio.xml",
        "views/pbx_pa_schedule.xml",
        "views/pbx_pa_device.xml",
        "views/pbx_pa_command.xml",
        "views/pbx_pa_log.xml",
        "wizards/pbx_pa_wizards.xml",
        "views/pbx_pa_menus.xml",
    ],
    "demo": ["demo/demo_data.xml"],
    "assets": {
        "web.assets_backend": [
            "pbx_telephony/static/src/**/*",
        ],
        "pbx_telephony.agent_assets": [
            "pbx_telephony/static/lib/*.js",
        ],
        "web.assets_unit_tests": [
            "pbx_telephony/static/tests/**/*",
        ],
    },
    "post_init_hook": "post_init_hook",
    "installable": True,
}
