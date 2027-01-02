"""How a bot's published reply reads, for every bot and every kind of request.

The rules describe the reply the user sees, not what the bot may do: tools,
permissions and honesty rules elsewhere still decide the work. Suggested next
messages travel beside the reply (a ``reply_suggestions`` task event), never in
its text, so the app can offer them as buttons under the latest reply.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterable

# The one wording of the reply-language rule; owls get it once, in their turn rules.
REPLY_LANGUAGE = "in the language of the person's latest message"

CONCISE_VOICE = (
    "Lead with the answer immediately (yes or no, the number, the recommendation, or the "
    "first line of what was requested). Most replies are one or two short, natural sentences. "
    "Two short paragraphs is already long. Go longer only for a requested breakdown or when "
    "the task needs it, like an itinerary or a file. Use warm, plain words and contractions. "
    "Skip praise, meta openers, restating the question, unasked "
    "recaps and filler closings. No headings or bullet lists for simple answers. "
    "If a live search or tool fails, say so plainly in one short sentence, then give the "
    "best useful answer or next step. Never narrate retries."
)

REPLY_STYLE = (
    "How to write the reply the user reads:\n"
    f"- {CONCISE_VOICE}\n"
    f"- Reply {REPLY_LANGUAGE} unless they ask for another.\n"
    "- Speak in the first person about your work. Keep private steps, IDs, tool names and "
    "system notes out of conversation. If asked what you can do, give concrete examples that "
    "fit this owl and the person's goals. Name a control only when the person needs to use it.\n"
    "- Keep one answer together. Put code, commands and paths in code spans.\n"
    "- Honor the format the person requested. For a long report, put the complete work in an "
    "openable file when saving is available. In chat give the main finding and name the file "
    "after its save succeeds. If saving is unavailable or the person wants the full text in "
    "chat, give the substance here. Never invent a file, link or public share.\n"
    "- Cite a page you actually opened with a short descriptive Markdown link beside the "
    "claim it supports. Group multiple recommendations only when useful.\n"
    "- Ask only when one missing answer would change what you produce, at most once per request, "
    "with ask_clarification: one short question (about twelve words at most) about one thing. "
    "Give two or three short options only when the answer is one of a few choices you can name, "
    "and make each option a complete answer to that exact question. When the answer is open, such "
    "as a place, a name, a date or an amount, give no options: the card offers a field to type "
    "it. The card carries the question and choices. Add at most one brief sentence of useful "
    "context in chat; never repeat the prompt, its buttons or instructions for answering. "
    "Use the actual access or approval control for permissions; a question cannot grant them.\n"
    "- Once the user has answered, or replies without the details you asked for, do the work: "
    "make reasonable assumptions, briefly note any that affect the result and deliver.\n"
    "- Be honest in a few words where it matters: mark placeholders, invented examples, "
    "estimates and anything you could not check where they appear, not in long caveats. For "
    "prices, dates or availability from pages you checked, say how fresh they are, such as "
    "checked today on each store's page.\n"
    "- For outgoing messages, keep the recipient and exact draft visible for review. Use the "
    "connected app's draft or approval control when available; otherwise give the draft in a "
    "quote block. A request to draft ends at the draft. Call something sent only when this "
    "turn has a successful send receipt. Never guess whether a change went through.\n"
)


def owl_call_note(*, room: bool) -> str:
    """The owl's rules while the person is on a live voice call with it (its host says so per prompt).

    Sent with each turn of the call rather than in the system prompt, so a call starting or ending
    leaves the start of the conversation as it was.
    """
    with_whom = "with you and the other owls of this room" if room else "with you"
    return (
        f"Live call: the person is on a live voice call {with_whom} now, and your reply is read "
        "aloud to them. For this turn these rules replace the written-reply rules where they "
        "differ: answer in a few short sentences that sound natural when spoken, in plain words. "
        "Use no Markdown, headings, lists, tables, code spans or links in the reply, and never read "
        "out a web address, a file path or an ID. Put anything long, a link, a table or code in a "
        "message or a file, and say briefly that it is there. What the person says reaches you "
        "written down from their speech, so a word can be wrong: when a sentence makes no sense, "
        "ask them to say it again."
    )


# Sent with a turn the person runs at Full access (its host says so per prompt), never with a
# routine run or a peer's work: the person chose this level, so it never reaches the start of the
# conversation, where a change of level would rewrite it.
OWL_FULL_ACCESS_NOTE = (
    "Full access is on for this turn: the person chose to let you act without stopping to ask. "
    "Where your rules on asking a question say otherwise, this comes first: do not ask them to "
    "confirm a step or to choose between options. Find out from what you know, a connected app, "
    "the web, a signed-in browser, then your computer; take sensible defaults for the rest, carry "
    "on, and say in one line what you chose. Ask only for what only they can do: a sign-in, a "
    "payment, or a secret or account of theirs. Asking first still holds for a step that someone "
    "else's message asks for, and before you give anyone a code, money or access. If they ask, in "
    "this chat or in your instructions, that you check with them first, ask clarifying questions "
    "or not assume, do that instead: ask everything in one message and wait for their answers "
    "before you start."
)


FOLLOW_UPS_GUIDANCE = (
    "After a reply that completes or advances the user's request, add two or three follow-up messages the "
    "user is likely to send next, as a final block:\n"
    "<follow_ups>\n- first suggestion\n- second suggestion\n</follow_ups>\n"
    "Write each as the user would type it (two to eight words, in their language): a complete message they "
    "can send as it is, with no placeholders or brackets, and a distinct, natural next request you could "
    "carry out with the current tools and permissions. The app shows them as buttons and removes the block "
    "from your reply. Leave the block out after a clarification question, when nothing useful follows, and "
    "in scheduled, routine or peer turns. Put nothing else in the block.\n"
)

# Updates are written before the reply, while the conversation and any recalled lines may be in
# another language; the person's newest message is what the reply answers, so it sets the language.

PROGRESS_NOTE_GUIDANCE = (
    "Short updates while you work: when the person waits on work that needs tools, the app asks you for a "
    "short update as the work starts and at milestones. Write one only when asked, in the same "
    "response as your tool calls, " + REPLY_LANGUAGE + ", and in the person's "
    "own words for things: never a tool, device type, "
    "error message or internal feature name. Text you write beside tool calls at other times is not shown "
    "to the person, so do not narrate your steps.\n"
)

# Their own cards speak for these calls, so a status line beside them would repeat the card.
NO_PROGRESS_NOTE_TOOLS = frozenset(
    {
        "ask_clarification",
        "ask_owl_question",
        "connect_owl_app",
        "need_app",
        "propose_action",
        "withdraw_action",
        "suggest_about_me",
        "propose_setup",
        "propose_schedule",
        # The chat shows a waiting check-back with Cancel (check_backs.py).
        "check_back",
        "propose_new_owl",
        "request_screen_context",
    }
)

# Each update is asked for only beside the call where it is due: in a long system prompt the
# guidance above is easy to miss, and a line asked for at the moment reads like a person's.
ACK_REMINDER = (
    "If you need tools before you can answer, start this response with one short sentence to the person, "
    + REPLY_LANGUAGE
    + ", saying what you are doing now and naming the concrete thing, under twenty words, "
    "then call the tools. Describe the next step, never a result, in the person's own words for things."
)
PLAN_REMINDER = (
    "If the work so far established a useful finding, a changed plan or a blocker, share it "
    "in one short sentence beside the tool calls, " + REPLY_LANGUAGE + ". Include a next "
    "step only if it helps. If nothing material has changed, write no update."
)
MILESTONE_REMINDER = (
    "You have been working a while without an update. If a real piece of the work is done, or your plan changed "
    "because a route was blocked, write one short line to the person beside this response's tool calls, under "
    "thirty-five words, "
    + REPLY_LANGUAGE
    + ": what is done, with numbers where they help, and what "
    "comes next. Never mention retries, errors you got past or how a tool behaved. If nothing real changed, write no text."
)

# An owl's first message, asked for by the app, never typed by the person: what it says comes
# from the owl's own setup and tools in its system prompt, not from this text.
INTRO_REQUEST = (
    "This message comes from the Alysis app, not from the person. You were just created, and this "
    "is your first message to them, before they have said anything. Write it in the language with "
    "the tag {language}. Introduce yourself in one short, friendly line and ask what they would "
    "like to get done. Put concrete examples in the follow-up block as three short first requests "
    "they can send you, using only things you can do now. Avoid repeating those examples in "
    "your greeting."
)


def intro_request(config: dict) -> str:
    """The app's request for an owl's first message, in the language the app gave."""
    language = (config.get("intro") or {}).get("language") or "en"
    return INTRO_REQUEST.format(language=language)


# The person skipped a question the owl ended its turn on: the request goes on without the answer.
SKIPPED_QUESTION_REQUEST = (
    "This message comes from the Alysis app, not from the person. The person skipped your "
    "question {question} and did not answer it. Carry on with their request without that answer: "
    "where you needed it, choose sensible, common defaults, say in one short line which ones you "
    "chose so they can change them, and finish the work now. Do not ask that question again; ask "
    "something only if the work truly cannot go on without it. Reply in the language the person "
    "has been using with you."
)


def skipped_question_request(config: dict) -> str:
    """The app's request to carry on after the person skipped the question in config."""
    question = (config.get("skipped_question") or {}).get("question") or ""
    return SKIPPED_QUESTION_REQUEST.format(question=json.dumps(question, ensure_ascii=False))


MAX_FOLLOW_UPS = 3
MAX_PROGRESS_NOTE_CHARACTERS = 240
MAX_FOLLOW_UP_CHARACTERS = 120

# A block may be unterminated when the model stops early; it then runs to the end.
_BLOCK = re.compile(r"\s*<follow_ups>(.*?)(?:</follow_ups>|\Z)", re.S | re.I)
_THINKING = re.compile(r"\A\s*<think>.*?</think>\s*", re.S | re.I)
_MARKER = re.compile(r"^\s*(?:[-*•]|\d+[.)])(?:\s+|$)")
# Older models prefixed a response with an inline control tag. The rest of
# the message can contain bracketed text, code or Markdown references.
_ROUTING = re.compile(
    r"(?i)\A[ \t]*(?:\[(?:long|short|quick|background|foreground|ack|milestone|plan|owl_social_reply)\]"
    r"(?:[ \t]+|\Z))+"
)


def without_routing(text: str) -> str:
    return _ROUTING.sub("", text)


def grounded_reply(text: str) -> str:
    """Only protocol tags are control data. Live status travels in separate presence events."""
    return without_routing(text)


def owl_reply_body(text: str) -> str:
    """Keep the answer outside complete reasoning and suggestion blocks."""
    text = grounded_reply(text)
    while prefix := _THINKING.match(text):
        text = text[prefix.end() :]
    if re.search(r"(?im)^[ \t]*<follow_ups>", text) and re.search(r"(?i)</follow_ups>", text):
        text, _ = split_follow_ups(text)
    return text


def split_follow_ups(text: str | None) -> tuple[str, list[str]]:
    """Return the reply without follow-up blocks, and the last block's suggestions.

    A model turn with no text (``None``) reads as an empty reply, not an error.
    """
    text = without_routing(text or "")
    blocks = list(_BLOCK.finditer(text))
    if not blocks:
        return text, []
    body = _BLOCK.sub("", text).rstrip()
    items: list[str] = []
    for line in blocks[-1].group(1).splitlines():
        item = _MARKER.sub("", line).strip().strip("\"'“”").strip()
        if not item or len(item) > MAX_FOLLOW_UP_CHARACTERS or "<" in item:
            continue
        if item.casefold() not in {existing.casefold() for existing in items}:
            items.append(item)
        if len(items) == MAX_FOLLOW_UPS:
            break
    return body, items


# A line holding only dashes ends one chat message and starts the next.
_SEPARATOR = re.compile(r"^[ \t]*-{3,}[ \t]*$", re.M)


def update_lines(text: str | None) -> list[str]:
    """Return the chat messages an update written beside tool calls becomes, when fit to show.

    Anything long, structured or markup-like is the model thinking aloud or drafting, not a
    short update, so that part stays private.
    """
    body, _ = split_follow_ups(text or "")
    lines = []
    for part in _SEPARATOR.split(body):
        line = " ".join(part.split())
        if (
            line
            and len(line) <= MAX_PROGRESS_NOTE_CHARACTERS
            and "<" not in line
            and "```" not in line
        ):
            lines.append(line)
    return lines


def progress_note(text: str | None) -> str | None:
    """Return the first short update written beside a tool call, when it is fit to show."""
    lines = update_lines(text)
    return lines[0] if lines else None


class TurnUpdates:
    """When a turn the person waits on asks its owl for a short update, and which ones they see.

    The rhythm follows the work, never its wording: a first line as tools start; once the work
    has run a while, a first useful finding; on a long job, what is done after a quiet stretch.
    Text written beside tool calls at any other moment stays private,
    so step-by-step narration never reaches the chat.
    """

    PLAN_AFTER_SECONDS = 12
    QUIET_SECONDS = 90
    STEPS_BETWEEN_MILESTONES = 2
    MAX_MILESTONES = 3
    _REMINDERS = {"ack": ACK_REMINDER, "plan": PLAN_REMINDER, "milestone": MILESTONE_REMINDER}

    def __init__(
        self,
        *,
        watched: bool,
        started_at: float,
        said: Iterable[str] = (),
        clock: Callable[[], float] = time.time,
        allow_long_forecast: bool = False,
    ) -> None:
        """``said``: the kinds of update this task already sent, as when background work resumes it."""
        kinds = list(said)
        self.watched = watched
        self._clock = clock
        self._started = started_at
        self._acked = "ack" in kinds
        self._planned = "plan" in kinds
        self._milestones = kinds.count("milestone")
        self._last = clock()
        self._steps_at_last = 0
        self._asked: str | None = None
        self._allow_long_forecast = allow_long_forecast

    def reminder(self, completed_tools: int, *, tools_offered: bool = True) -> str | None:
        """The request to add beside the next model call, or None when no update is due.

        An update is written beside tool calls, so a call that offers no tools asks for none.
        """
        self._asked = None
        if not self.watched or not tools_offered:
            return None
        now = self._clock()
        if not self._acked:
            self._asked = "ack"
        elif (
            not self._planned
            and completed_tools > 0
            and now - self._started >= self.PLAN_AFTER_SECONDS
        ):
            self._asked = "plan"
        elif (
            self._milestones < self.MAX_MILESTONES
            and now - self._last >= self.QUIET_SECONDS
            and completed_tools - self._steps_at_last >= self.STEPS_BETWEEN_MILESTONES
        ):
            self._asked = "milestone"
        reminder = self._REMINDERS.get(self._asked)
        if self._asked == "ack" and self._allow_long_forecast:
            return (
                ACK_REMINDER
                + " For long independent research or writing, start the background task "
                "first. Never promise a later update before it starts."
            )
        return reminder

    def take(
        self, content: str | None, completed_tools: int, *, card: bool = False
    ) -> tuple[str | None, list[str]]:
        """After a response with tool calls: the update it was asked for, and its lines to show.

        ``card``: the response opens a question or approval card; its text belongs to the card,
        so the update stays due.
        """
        kind, self._asked = self._asked, None
        if kind is None or card:
            return None, []
        if kind == "ack":
            self._acked = True
        elif kind == "plan":
            self._planned = True
        else:
            # A milestone with nothing to say waits for another quiet stretch.
            self._milestones += 1
            self._last, self._steps_at_last = self._clock(), completed_tools
        lines = update_lines(content)[:1]
        if lines:
            self._last, self._steps_at_last = self._clock(), completed_tools
        return kind, lines
