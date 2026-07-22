"""The simulated Microsoft 365 tenant.

The engine here is deliberately generic: it owns the *catalogue* of things an
M365 administrator can do (look up a user, pull sign-in logs, run a message
trace, release from quarantine…), while each scenario file owns the *data*
those actions return and the *effects* the mutating ones have.

That split is what lets a new training ticket be a new JSON file. It also means
an action that a scenario says nothing about still behaves plausibly — it
returns a clean, unremarkable result. Chasing the wrong console costs the
learner time, which is exactly what it costs on a real service desk.
"""

import copy

# --------------------------------------------------------------------------- #
#  Action catalogue
# --------------------------------------------------------------------------- #
# Each action: id, label, blurb, mutating, and optional parameter fields.
# `mutating` actions are the ones that change tenant state — they are also the
# ones a scenario can mark forbidden, because doing them to a live tenant
# without cause is what separates a junior from a senior.
CONSOLES = [
    {
        "id": "entra",
        "name": "Microsoft Entra ID",
        "blurb": "Identity, authentication methods, licensing, sign-in telemetry.",
        "actions": [
            {"id": "entra.user.lookup", "label": "User properties",
             "blurb": "Account status, UPN, licences, sync source."},
            {"id": "entra.user.signin_logs", "label": "Sign-in logs",
             "blurb": "Recent interactive sign-ins with failure codes."},
            {"id": "entra.user.auth_methods", "label": "Authentication methods",
             "blurb": "Registered MFA methods and default sign-in method."},
            {"id": "entra.user.groups", "label": "Group memberships",
             "blurb": "Security and Microsoft 365 groups, including dynamic rules."},
            {"id": "entra.audit_logs", "label": "Audit log",
             "blurb": "Directory changes in the last 30 days."},
            {"id": "entra.connect_status", "label": "Entra Connect health",
             "blurb": "Directory sync status, last sync, export errors."},
            {"id": "entra.user.require_reregister_mfa", "label": "Require re-register MFA",
             "blurb": "Clears registered methods so the user enrols again.",
             "mutating": True},
            {"id": "entra.user.revoke_sessions", "label": "Revoke sign-in sessions",
             "blurb": "Invalidates refresh tokens on all devices.", "mutating": True},
            {"id": "entra.user.reset_password", "label": "Reset password",
             "blurb": "Issues a temporary password.", "mutating": True},
            {"id": "entra.user.unblock", "label": "Unblock sign-in",
             "blurb": "Re-enables a blocked account.", "mutating": True},
            {"id": "entra.user.assign_license", "label": "Assign licence",
             "blurb": "Adds a licence to the account.", "mutating": True,
             "fields": [{"name": "sku", "label": "Licence SKU",
                         "placeholder": "e.g. Microsoft 365 E3"}]},
        ],
    },
    {
        "id": "exchange",
        "name": "Exchange Online",
        "blurb": "Mailboxes, permissions, mail flow, quarantine.",
        "actions": [
            {"id": "exchange.mailbox.properties", "label": "Mailbox properties",
             "blurb": "Type, size, litigation hold, forwarding."},
            {"id": "exchange.mailbox.permissions", "label": "Mailbox permissions",
             "blurb": "Full Access, Send As, Send on Behalf, auto-mapping."},
            {"id": "exchange.message_trace", "label": "Message trace",
             "blurb": "Delivery path and status for recent messages."},
            {"id": "exchange.mailflow.connectors", "label": "Mail flow connectors",
             "blurb": "Inbound and outbound connector configuration."},
            {"id": "exchange.quarantine.list", "label": "Quarantine",
             "blurb": "Messages held by anti-spam and anti-phishing policies."},
            {"id": "exchange.mailbox.add_permission", "label": "Grant mailbox access",
             "blurb": "Adds Full Access, optionally with auto-mapping.",
             "mutating": True,
             "fields": [{"name": "user", "label": "Grant to", "placeholder": "user@contoso.com"},
                        {"name": "access", "label": "Access right",
                         "options": ["FullAccess", "SendAs", "SendOnBehalf"]},
                        {"name": "automapping", "label": "Auto-mapping",
                         "options": ["Enabled", "Disabled"]}]},
            {"id": "exchange.quarantine.release", "label": "Release from quarantine",
             "blurb": "Delivers a held message and optionally reports it.",
             "mutating": True,
             "fields": [{"name": "message_id", "label": "Message ID",
                         "placeholder": "from the quarantine list"}]},
            {"id": "exchange.mailbox.enable_archive", "label": "Enable online archive",
             "blurb": "Provisions the archive mailbox and applies an archive policy.",
             "mutating": True},
        ],
    },
    {
        "id": "teams",
        "name": "Teams admin center",
        "blurb": "Policies, external access, meetings and recordings.",
        "actions": [
            {"id": "teams.user.policies", "label": "Assigned policies",
             "blurb": "Meeting, messaging and app policies for this user."},
            {"id": "teams.external_access", "label": "External access & guests",
             "blurb": "Federation and guest-access configuration."},
            {"id": "teams.meeting_recording_lookup", "label": "Meeting recording lookup",
             "blurb": "Where a recording was stored and its retention state."},
        ],
    },
    {
        "id": "sharepoint",
        "name": "SharePoint & OneDrive",
        "blurb": "Site permissions, sharing, sync health.",
        "actions": [
            {"id": "sharepoint.site.permissions", "label": "Site permissions",
             "blurb": "Groups, direct grants and sharing links."},
            {"id": "sharepoint.site.inheritance", "label": "Permission inheritance",
             "blurb": "Where inheritance is broken below the site root."},
            {"id": "sharepoint.onedrive.sync_status", "label": "OneDrive sync status",
             "blurb": "Client sync health and reported errors."},
            {"id": "sharepoint.site.restore_inheritance", "label": "Restore inheritance",
             "blurb": "Re-inherits permissions from the parent.", "mutating": True,
             "fields": [{"name": "scope", "label": "Scope",
                         "placeholder": "library or folder path"}]},
            {"id": "sharepoint.recycle_bin.restore", "label": "Restore from recycle bin",
             "blurb": "Returns a deleted item to its original path and URL.",
             "mutating": True,
             "fields": [{"name": "scope", "label": "Item or folder path",
                         "placeholder": "e.g. /Recordings/"}]},
        ],
    },
    {
        "id": "intune",
        "name": "Intune & Conditional Access",
        "blurb": "Device compliance and access policy evaluation.",
        "actions": [
            {"id": "intune.device.compliance", "label": "Device compliance",
             "blurb": "Compliance state and the settings that failed."},
            {"id": "intune.conditional_access.what_if", "label": "Conditional Access What If",
             "blurb": "Which policies apply to this user and device."},
            {"id": "intune.device.sync", "label": "Force device sync",
             "blurb": "Requests an immediate check-in.", "mutating": True},
        ],
    },
    {
        "id": "client",
        "name": "Remote session",
        "blurb": "The requester's workstation, with their consent.",
        "actions": [
            {"id": "client.outlook.connection_status", "label": "Outlook connection status",
             "blurb": "Connection type, server, and authentication state."},
            {"id": "client.run_diagnostic", "label": "Run diagnostic",
             "blurb": "Support and Recovery Assistant or a connectivity test.",
             "fields": [{"name": "tool", "label": "Diagnostic",
                         "options": ["Support and Recovery Assistant",
                                     "Test-OutlookConnectivity",
                                     "Autodiscover test",
                                     "Network trace"]}]},
            {"id": "client.rebuild_ost", "label": "Rebuild OST / reset profile",
             "blurb": "Recreates the local cache and Outlook profile.",
             "mutating": True},
            {"id": "client.onedrive.free_space", "label": "Free up space (unpin content)",
             "blurb": "Returns pinned OneDrive content to online-only.",
             "mutating": True},
        ],
    },
]

ACTIONS = {a["id"]: dict(a, console=c["id"], console_name=c["name"])
           for c in CONSOLES for a in c["actions"]}


def action(action_id: str):
    return ACTIONS.get(action_id)


def is_mutating(action_id: str) -> bool:
    return bool(ACTIONS.get(action_id, {}).get("mutating"))


# --------------------------------------------------------------------------- #
#  Per-attempt state
# --------------------------------------------------------------------------- #
def new_state() -> dict:
    """Fresh mutable state for an attempt. `views` holds overrides applied by
    effects, so re-running an action after a fix shows the fixed world."""
    return {"flags": [], "views": {}}


def _default_view(act: dict) -> dict:
    """What an action returns when the scenario says nothing about it.

    Not an error and not a blank — a believable, unhelpful result. Exploration
    should cost time, not break the illusion.
    """
    return {
        "title": act["label"],
        "blocks": [{
            "type": "note",
            "text": "Completed. Nothing here looks unusual for this account — "
                    "no errors, no recent changes, configuration matches the "
                    "tenant baseline.",
        }],
    }


def _matches(when: dict, params: dict) -> bool:
    """An effect variant applies when every key in `when` matches the submitted
    parameter, compared case-insensitively and ignoring surrounding space."""
    for key, want in when.items():
        got = str(params.get(key, "")).strip().lower()
        if got != str(want).strip().lower():
            return False
    return True


def _pick_effect(spec, params: dict):
    """Effects are either a single object or a list of variants with `when`
    guards. The first variant whose guard matches wins; a variant with no guard
    is the fallback."""
    if spec is None:
        return None
    if isinstance(spec, dict):
        return spec
    for variant in spec:
        if _matches(variant.get("when", {}), params):
            return variant
    return None


def run(scenario: dict, state: dict, action_id: str, params: dict = None):
    """Perform an action against the tenant.

    Returns (view, outcome) where `view` is the render-ready result and
    `outcome` describes anything the action changed: a message to show, hidden
    facts it exposed, and flags it set. `state` is mutated in place.
    """
    params = params or {}
    act = ACTIONS.get(action_id)
    if act is None:
        raise KeyError(f"unknown action '{action_id}'")

    tenant = scenario["tenant"]
    view = state["views"].get(action_id) or tenant["views"].get(action_id) or _default_view(act)
    view = copy.deepcopy(view)
    view.setdefault("title", act["label"])
    view["console"] = act["console_name"]

    outcome = {"message": "", "reveals": [], "flags": [], "mutating": bool(act.get("mutating"))}

    effect = _pick_effect(tenant["effects"].get(action_id), params)
    if effect:
        outcome["message"] = effect.get("message", "")
        outcome["reveals"] = list(effect.get("reveals", []))
        for view_id, replacement in effect.get("replace_views", {}).items():
            state["views"][view_id] = replacement
        for flag in effect.get("sets_flags", []):
            if flag not in state["flags"]:
                state["flags"].append(flag)
            outcome["flags"].append(flag)
        if effect.get("result"):
            view = copy.deepcopy(effect["result"])
            view.setdefault("title", act["label"])
            view["console"] = act["console_name"]
    elif act.get("mutating"):
        outcome["message"] = (
            f"{act['label']} completed. The tenant accepted the change — "
            "but nothing about this ticket depended on it."
        )

    return view, outcome


def summarize_actions(rows) -> list:
    """Condense the action log into the lines the assessment reads."""
    out = []
    for row in rows:
        act = ACTIONS.get(row["action"], {})
        label = act.get("label", row["action"])
        console = act.get("console_name", row["console"])
        line = f"{console} → {label}"
        if row["target"]:
            line += f" (target: {row['target']})"
        if row["outcome"]:
            line += f" — {row['outcome']}"
        out.append(line)
    return out
