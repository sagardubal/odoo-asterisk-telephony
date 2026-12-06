/*
    Copyright 2025 Dixmit
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
*/

import {_t} from "@web/core/l10n/translation";

export function normalize(str) {
    return str
        .toLowerCase()
        .replaceAll(/\p{Diacritic}/gu, "")
        .normalize("NFD");
}

export function matchString(targetString, substring) {
    if (!targetString) {
        return false;
    }
    return normalize(targetString).includes(normalize(substring));
}

export function durationStr(duration) {
    if (!duration) {
        return "";
    }
    const minutes = Math.floor(duration / 60);
    const seconds = duration % 60;
    if (!minutes) {
        switch (seconds) {
            case 0:
                return _t("less than a second");
            case 1:
                return _t("1 second");
            default:
                return _t("%(seconds)s seconds", {seconds});
        }
    }
    if (!seconds) {
        switch (minutes) {
            case 1:
                return _t("1 minute");
            case 2:
                return _t("2 minutes");
            default:
                return _t("%(minutes)s minutes", {minutes});
        }
    }
    return _t("%(minutes)s min %(seconds)s sec", {minutes, seconds});
}

/*
    Added in this module: plain functions behind the phone widget's Contacts
    tab and Redial button, kept free of Owl state so they are easy to test.
*/

/**
 * Phone directory rows (res.partner.pbx_phone_directory: every FreePBX
 * number) that match the search box: name, label ("Shared desk", "Team"),
 * the people on a shared desk, or the number itself.
 */
export function filterDirectory(rows, search) {
    const list = Array.isArray(rows) ? rows : [];
    const term = (search || "").trim();
    if (!term) {
        return list;
    }
    return list.filter(
        (row) =>
            String(row.number || "").includes(term) ||
            [row.name, row.label, row.people].some((x) => matchString(x, term))
    );
}

/** The number to redial from pbx_redial_number's answer ("" = none). */
export function redialTarget(res) {
    const number = res && typeof res.number === "string" ? res.number.trim() : "";
    return number;
}

/** CSS class of a directory row's status dot. */
export function directoryStatusClass(row) {
    return (
        {online: "text-success", offline: "text-danger"}[row && row.status] || "text-muted"
    );
}

/**
 * Compact call duration for the boards: "1h 05m", "3m 07s", "42s" (
 * one copy for the dashboard, timeline and telecaller board).
 */
export function fmtHMS(sec) {
    const s = Math.round(sec || 0);
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (h) {
        return `${h}h ${String(m).padStart(2, "0")}m`;
    }
    return m ? `${m}m ${String(s % 60).padStart(2, "0")}s` : `${s}s`;
}

/** The period buttons shared by the dashboards ([key, label]). */
export function dashboardPeriods() {
    return [
        ["today", _t("Today")],
        ["yesterday", _t("Yesterday")],
        ["week", _t("This week")],
        ["month", _t("This month")],
        ["30d", _t("Last 30 days")],
    ];
}
