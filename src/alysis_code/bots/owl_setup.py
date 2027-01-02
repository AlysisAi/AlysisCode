"""What an owl is told on the turn the person asks it to set itself up.

The host says so per prompt (_meta.alysis.owlSetup), with the facts the steps depend on: the folder
the owl works in today and whether it can connect apps itself. The steps ride with that turn only,
after the conversation, so a setup request leaves the start of the conversation as it was and no
other turn pays for them.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

_NO_APP = "so you can't connect an app such as Gmail yourself. If the job needs one,"
_KEY_PLACE = "Composio project key in Settings, AI, Other services, under Self-host connected apps"

# Whether the owl can connect an app itself, as its host sees it on this turn.
OWL_SETUP_APPS: Mapping[str, str] = {
    "available": (
        " Connect each app or account the job needs, such as Gmail, Slack or Notion, yourself "
        "instead of sending them to settings: in this same turn, even with questions still open, "
        "make COMPOSIO_MANAGE_CONNECTIONS for its toolkit (for example gmail) your last call; find "
        "it with tool_search when it isn't among your tools. They get a Connect card in this chat; "
        "end the turn there, and you go on by yourself once it is connected."
    ),
    "no-tools": (
        f" You have no connected-app tools, {_NO_APP} ask them to open your settings, Access, "
        "Connected apps, turn it on, connect the app with Connect an app… and give you its tools."
    ),
    "off": (
        f" Connected apps are switched off for you, {_NO_APP} ask them to turn on Connected apps in "
        "your settings under Access, then tell you to go on; you can start the connection after "
        "that."
    ),
    "cloud-not-answering": (
        " Connected apps come with their Alysis Cloud plan but aren't answering right now, "
        f"{_NO_APP} say so in one sentence and suggest trying again in a few minutes."
    ),
    "not-answering": (
        f" Connected apps aren't answering right now, {_NO_APP} say so in one sentence: restarting "
        f"Alysis Owls usually brings them back, or they can add their own {_KEY_PLACE}."
    ),
    "not-set-up": (
        f" Connected apps aren't set up here, {_NO_APP} say so in one sentence: they are set up by "
        f"adding a {_KEY_PLACE}."
    ),
    "unsupported": (
        f" Your current model can't use connected apps, {_NO_APP} say so in one sentence."
    ),
}

_CHIEF = (
    " You are also the Chief of Staff, and setting yourself up does not change that: keep your "
    "Chief duties, add this job to your standing instructions instead of replacing them, and "
    "never write that this job is all you do."
)


def parse_owl_setup(value: Any) -> dict[str, Any] | None:
    """_meta.alysis.owlSetup as the host sends it: {"folder": path or "", "apps": one of
    OWL_SETUP_APPS}, and "answering": true on the person's next message after their setup request
    (owlSetup: 2). None for any other shape: how a turn is coached never fails it. The folder is
    the person's own path, quoted where the steps name it, and never holds a line break."""
    if not isinstance(value, Mapping) or set(value) - {"folder", "apps", "answering"}:
        return None
    folder, apps = value.get("folder", ""), value.get("apps")
    answering = value.get("answering", False)
    if not isinstance(folder, str) or len(folder) > 1024 or apps not in OWL_SETUP_APPS:
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in folder) or not isinstance(answering, bool):
        return None
    return {"folder": folder, "apps": str(apps), **({"answering": True} if answering else {})}


def owl_setup_note(*, folder: str, apps: str, chief: bool, answering: bool = False) -> str:
    """The steps for a turn on which the person asked the owl to set itself up, or, `answering`,
    for their next message, which most often answers the owl's setup questions."""
    where = (
        f"which folder on this computer it should work in (today that is {json.dumps(folder)}; "
        "offer to keep it)"
        if folder
        else "which folder on this computer it should work in (today it has none and works in a "
        "private workspace; offer to keep that, or ask for a path)"
    )
    questions = (
        " If your last message asked them setup questions, this message answers them: don't ask "
        "them again, and don't ask what you can find out yourself, such as the apps you can "
        "connect or your working folder ("
        + (f"today {json.dumps(folder)}" if folder else "today your private workspace")
        + "; keep it unless they name another). Ask only for a choice that is still missing and "
        "changes what you would build; otherwise go on now. If you already finished setting "
        "yourself up, just answer this message."
        if answering
        else " First ask at most four questions, only ones whose answers change what you would "
        "build and that you can't find out yourself: what the job is, when it should happen (when "
        "they ask, on a schedule, or when something arrives), which apps or accounts it touches, "
        f"and {where}."
    )
    return (
        (
            "The person asked you to set yourself up in their previous message, and this is "
            "their reply. On this turn, go on configuring yourself from what they tell you."
            if answering
            else "The person asked you to set yourself up. On this turn, configure yourself from "
            "what they tell you."
        )
        + (_CHIEF if chief else "")
        + questions
        + " Then, before any action, tell them in plain words what you intend: who you will be, what "
        "you will do and when, where you will work, what you will need from them, and what you "
        "will not do. Ask for missing choices, never for an extra yes to what they already asked "
        "for: where your approval level asks first, its card asks for you, and each change to your "
        "profile or routines comes with an Undo."
        " Send one message that describes the changes, then make the calls, and follow each "
        "result: if it applied, go on without asking again; if it waits for their decision, end "
        "the turn there. Don't repeat the list, and don't say a change is made until its result "
        "says so."
        " Use mcp__agents__propose_profile for who you are, your standing instructions and your "
        "working folder (cwd); keep the standing instructions short, and put a step-by-step "
        "procedure in a skill with mcp__agents__skill_manage, or plainly in your standing "
        "instructions when that action isn't there. Use mcp__agents__trigger for a schedule, an app "
        "event or a webhook they describe, and mcp__agents__request_credential for a missing token. "
        "Look up any of these actions by its full name when it isn't shown."
        + OWL_SETUP_APPS[apps]
        + " For a website no connected app covers, call mcp__agents__request_sign_in at its "
        "sign-in page so they sign in themselves; never ask for a password or code in chat. Gmail "
        "and other Google accounts connect only as connected apps: Google blocks sign-in in your "
        "browser."
        " Full access does not answer your questions for them, supply a credential, or give "
        "another owl wider permissions; a credential still needs their secure entry. Say plainly "
        "which changes failed or were cancelled."
        " Finish by saying exactly what is left for them to do by hand, such as making a "
        "third-party app or bot token, or deciding a change that waits for them."
    )
