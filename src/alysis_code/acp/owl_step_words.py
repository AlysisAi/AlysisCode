"""What the host's own steps are called on an owl's approval card.

The host lists its tools by id, without a title for people. A card made from an id asks "Mcp server
(notes)?", which says neither what happens nor whether something is added or removed. Each entry is
the question and the step's own id, which a client shows in the person's language. A tool with
several actions has one entry per action, and one for an action this list doesn't know yet.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

#: By tool, or by tool and what it does: ("skill_manage", "delete").
_WORDS: dict[str | tuple[str, str], tuple[str, str]] = {
    # The chat and what is shown in it
    "attach_file": ("Add this file to the chat?", "fileAttach"),
    "show_widget": ("Show a form or a question in the chat?", "widgetShow"),
    "show_draft": ("Show this draft in the chat?", "draftShow"),
    "show_html": ("Show this page in the chat?", "pageShow"),
    "send_voice_note": ("Add this voice note to the reply?", "voiceNote"),
    "show_screen": ("Show the owl's screen in the call?", "screenShow"),
    ("show_screen", "stop"): ("Stop showing the owl's screen in the call?", "screenHide"),
    "end_call": ("End this call?", "callEnd"),
    "close_thread": ("Mark this chat as finished?", "threadClose"),
    "rename_thread": ("Rename this chat?", "threadRename"),
    "chat_folders": ("Change the owl's chat folders?", "chatFolders"),
    ("chat_folders", "list"): ("Look at the owl's chat folders?", "chatFoldersList"),
    ("chat_folders", "create"): ("Create a chat folder?", "chatFolderCreate"),
    ("chat_folders", "move"): ("Move a chat to or from a folder?", "chatFolderMove"),
    # What the person is asked for
    "request_credential": ("Ask you for a password or key on a secure card?", "secretRequest"),
    "request_sign_in": ("Hand this step over to you?", "stepHandover"),
    # Messages
    "message_person": ("Send this message to a person's inbox?", "personMessage"),
    "post_to_room": ("Post this message in the team room?", "roomPost"),
    "post_to_thread": ("Post this in another chat?", "threadPost"),
    ("post_to_thread", "react"): ("React to a message?", "messageReact"),
    # Pages and apps others can open
    "publish_page": ("Publish this page for anyone with the link?", "pagePublish"),
    ("publish_page", "owner"): ("Publish this page?", "pagePublishOwner"),
    "unpublish_page": ("Take this page offline?", "pageUnpublish"),
    "publish_app": ("Publish this app for anyone with the link?", "appPublish"),
    ("publish_app", "delete"): ("Take this app offline for good?", "appDelete"),
    "check_app_hosting": ("Look at the space for your published apps?", "hostingRead"),
    # Work of its own, and later work
    "start_thread": ("Start a separate job?", "jobStart"),
    "burst": ("Suggest splitting this job into parts?", "jobSplit"),
    "run_workflow": ("Run this saved workflow?", "workflowRun"),
    "workflow_edit": ("Change this saved workflow?", "workflowChange"),
    "wait_until": ("Watch for this and tell you when it happens?", "waitStart"),
    "cancel_wait": ("Stop watching for this?", "waitStop"),
    "check_back": ("Come back to this chat later?", "returnLater"),
    ("check_back", "cancel"): ("Cancel a planned return to this chat?", "returnCancel"),
    ("check_back", "list"): ("Look at the planned returns to this chat?", "returnList"),
    # A routine's changes have a card of their own (owl_decisions).
    ("trigger", "review"): ("Show you this routine to review?", "routineReview"),
    "retry_thread": ("Let another owl try its work again?", "workRetry"),
    # The owl itself, its notes and skills
    "propose_profile": ("Change this owl's profile?", "profileChange"),
    "propose_model": ("Change the model this owl uses?", "modelChange"),
    "memory_update": ("Change this owl's saved notes?", "noteChange"),
    ("memory_update", "append"): ("Save this note?", "noteSave"),
    ("memory_update", "prefer"): ("Save this note?", "noteSave"),
    "memory_log": ("Add this line to the owl's log?", "logAdd"),
    "skill_manage": ("Change this owl's skills?", "skillsChange"),
    ("skill_manage", "create"): ("Add this skill?", "skillCreate"),
    ("skill_manage", "update"): ("Change this skill?", "skillChange"),
    ("skill_manage", "patch"): ("Change this skill?", "skillChange"),
    ("skill_manage", "rename"): ("Rename this skill?", "skillRename"),
    ("skill_manage", "import"): ("Install this skill from the internet?", "skillImport"),
    ("skill_manage", "enable"): ("Turn this skill on?", "skillEnable"),
    ("skill_manage", "disable"): ("Turn this skill off?", "skillDisable"),
    ("skill_manage", "delete"): ("Delete this skill?", "skillDelete"),
    # The team
    "propose_team_memory": ("Save this note for the whole team?", "teamNoteSave"),
    ("propose_team_memory", "forget"): ("Forget this team note?", "teamNoteForget"),
    "propose_team_setup": ("Change your team of owls this way?", "teamSetup"),
    "propose_bot_deletion": (
        "Delete this owl, with its chats, notes and skills?",
        "owlDelete",
    ),
    "list_team_library": ("Look at the ready-made teams?", "teamLibrary"),
    "manage_room": ("Change this team room?", "roomChange"),
    ("manage_room", "create"): ("Create this team room?", "roomCreate"),
    ("manage_room", "add_members"): ("Add owls to this team room?", "roomAdd"),
    ("manage_room", "remove_members"): ("Remove owls from this team room?", "roomRemove"),
    ("manage_room", "rename"): ("Rename this team room?", "roomRename"),
    ("manage_room", "new_thread"): ("Start a new chat in this team room?", "roomThread"),
    "share": ("Share a template of this owl or team?", "templateShare"),
    ("share", "export"): ("Prepare a template to share?", "templateExport"),
    ("share", "publish"): ("Publish a template for everyone?", "templatePublish"),
    ("share", "publish_to_repo"): ("Publish a template to this repository?", "templateRepository"),
    ("share", "add_to_team_library"): ("Add a template to the team library?", "templateAdd"),
    ("share", "import"): ("Bring in a template from this link?", "templateImport"),
    ("share", "list_team_library"): ("Look at the team library?", "templateList"),
    ("share", "import_from_team_library"): (
        "Bring in a template from the team library?",
        "templateImportTeam",
    ),
    # Tool servers and settings
    "mcp_server": ("Change the connected tool servers?", "toolServers"),
    ("mcp_server", "list"): ("Look at the connected tool servers?", "toolServersList"),
    ("mcp_server", "add"): ("Connect this tool server?", "toolServerAdd"),
    ("mcp_server", "update"): ("Change this tool server?", "toolServerChange"),
    ("mcp_server", "enable"): ("Turn this tool server on?", "toolServerEnable"),
    ("mcp_server", "disable"): ("Turn this tool server off?", "toolServerDisable"),
    ("mcp_server", "restart"): ("Restart this tool server?", "toolServerRestart"),
    ("mcp_server", "test"): ("Test this tool server?", "toolServerTest"),
    ("mcp_server", "sign_in"): ("Sign in to this tool server?", "toolServerSignIn"),
    ("mcp_server", "sign_out"): ("Sign out of this tool server?", "toolServerSignOut"),
    ("mcp_server", "remove"): (
        "Remove this tool server and its saved keys?",
        "toolServerRemove",
    ),
    "app_settings": ("Change a setting of Alysis?", "settingChange"),
    ("app_settings", "show_card"): ("Show this setting in the chat?", "settingShow"),
    ("app_settings", "set_theme"): ("Change how Alysis looks?", "themeChange"),
    ("app_settings", "add_theme_asset"): ("Use this picture in how Alysis looks?", "themePicture"),
    ("app_settings", "undo_theme"): ("Undo a change to how Alysis looks?", "themeUndo"),
    # Computers
    "vm_exec": ("Run this command on the owl's own computer?", "commandOwls"),
    "shared_computer": ("Use a computer you shared?", "sharedUse"),
    ("shared_computer", "list_files"): ("Look at files on a computer you shared?", "sharedList"),
    ("shared_computer", "read_file"): ("Read this file on a computer you shared?", "sharedRead"),
    ("shared_computer", "write_file"): ("Write this file on a computer you shared?", "sharedWrite"),
    ("shared_computer", "edit_file"): ("Change this file on a computer you shared?", "sharedEdit"),
    ("shared_computer", "append_file"): (
        "Change this file on a computer you shared?",
        "sharedEdit",
    ),
    ("shared_computer", "delete_file"): (
        "Delete this file on a computer you shared?",
        "sharedDelete",
    ),
    ("shared_computer", "run_command"): (
        "Run this command on a computer you shared?",
        "sharedCommand",
    ),
    ("shared_computer", "computer_tools"): (
        "Look at what the owl can do on a computer you shared?",
        "sharedTools",
    ),
    ("shared_computer", "computer_call"): ("Control a computer you shared?", "sharedControl"),
    # Looking things up, and making sound and video
    "decide": ("Ask another model to judge this?", "modelAsk"),
    "extract": ("Pick these details out of a text or picture?", "detailsExtract"),
    "x_search": ("Look this up on X, for a small fee?", "searchPosts"),
    "research_search": ("Look for a research service?", "researchFind"),
    "research_endpoint": ("Look at this research service?", "researchRead"),
    "research_call": ("Use this paid research service?", "researchCall"),
    "generate_speech": ("Make this audio file?", "audioMake"),
    "generate_video": ("Make this video, paid through your own video key?", "videoMake"),
    ("generate_video", "price"): ("Look up what this video would cost?", "videoPrice"),
}
_DATA_WORDS = {
    "data_load": ("Load this data into the owl's tables?", "dataLoad"),
    "data_describe": ("Look at this data?", "dataDescribe"),
    "data_sql": ("Run this query on the owl's tables?", "dataQuery"),
    "data_show": ("Show this table or chart?", "dataShow"),
    "data_export": ("Save this data as a file?", "dataExport"),
}


def _returning(arguments: Mapping[str, Any]) -> str:
    return "cancel" if arguments.get("cancel") else "" if arguments.get("when") else "list"


#: Tools whose fields say what they do, without an "action".
_DOES: dict[str, Callable[[Mapping[str, Any]], str]] = {
    "show_screen": lambda arguments: "stop" if arguments.get("show") is False else "",
    "generate_video": lambda arguments: "price" if arguments.get("quote") is True else "",
    "publish_page": lambda arguments: str(arguments.get("visibility") or ""),
    "post_to_thread": lambda arguments: (
        "react" if arguments.get("reaction") and not arguments.get("message") else ""
    ),
    "check_back": _returning,
}


def step_words(server: str, tool: str, arguments: Mapping[str, Any]) -> tuple[str, str] | None:
    """The question for a step of the host's own servers, and its id. None for one without words."""
    if server == "data":
        return _DATA_WORDS.get(tool)
    if server != "agents":
        return None
    does = _DOES[tool](arguments) if tool in _DOES else arguments.get("action")
    known = _WORDS.get((tool, does)) if isinstance(does, str) and does else None
    return known or _WORDS.get(tool)
