# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Render FreePBX queue definitions from Odoo teams (/pbx_telephony/queues).

FreePBX queues are GUI-managed, so the default output is a checklist for
Applications > Queues. `--format json` gives the raw data.
"""

import json


def render_markdown(data):
    out = ["# Queues to configure in FreePBX (Applications > Queues)", ""]
    out.append("| Queue | Name | Strategy | Static agents (one per line) |")
    out.append("|---|---|---|---|")
    for q in data.get("queues", []):
        agents = "<br>".join(f"{m['extension']},0" for m in q.get("members", []))
        out.append(f"| {q['queue_extension']} | {q['name']} | {q['strategy']} | {agents} |")
    out += [
        "",
        "Per queue, also set:",
        "- Ring strategy: ringall; Agent timeout: 20; Retry: 5; Max wait: 120 s",
        "- Fail over destination: the team voicemail / Terminate call",
        f"- Default queue (unknown caller, routing errors): {data.get('default_queue') or '-'}",
        "",
        "Agents ring as `Local/<ext>@from-queue/n`, which follows the extension's",
        "Follow Me (desk + browser phones + analog).",
    ]
    return "\n".join(out)


def render(data, fmt="markdown"):
    if fmt == "json":
        return json.dumps(data, indent=2)
    return render_markdown(data)
