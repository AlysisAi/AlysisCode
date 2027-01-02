from __future__ import annotations

import json
import re
import shlex
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from ...llm.tool_call_markup import contains_tool_call_markup
from ...owl_computer.sending import owl_step_sends
from ...owl_unseen_steps import UnseenSteps
from ...person_request import host_call_reads, host_schedule_tool
from ...text_normalization import normalize_for_matching
from ...tools.registry import get_builtin_tool_metadata
from ...verification_command_analysis import (
    VerificationCommandEvidentiaryCapability,
    analyze_verification_command,
)
from ..owl_outcome_check import UnconfirmedStep
from ..prompt_context import (
    MAX_POST_EXPLORE_ANCHOR_PATHS,
    _extract_repo_relative_paths_from_text,
    _normalize_repo_relative_hint_path,
)
from ..verification import _runtime_message

MAX_RECENT_EXPLORATION_PATHS = 12
_EXPLORATION_FALLBACK_TOOL_NAMES = {
    "fs_read",
    "fs_list",
    "symbol_search",
    "repo_map",
    "search_rg",
    "history_search",
    "git_status",
    "git_diff",
    "git_history",
}
_ACTION_PROGRESS_FALLBACK_TOOL_NAMES = {
    "fs_edit",
    "fs_move",
    "fs_copy",
    "fs_delete",
    "fs_mkdir",
    "fs_write",
    "git_apply_patch",
    "verify_run",
}
_ACTION_PROGRESS_TOOL_CATEGORIES = {"write", "verify", "subagent"}
_EXPLORATION_TOOL_CATEGORIES = {"read", "search", "history"}
_SUBAGENT_READ_CONTROL_TOOL_NAMES = {
    "subagent_cancel",
    "subagent_send",
    "subagent_status",
}
_SUBAGENT_EFFECT_CLASSIFIED_TOOL_NAMES = {
    "subagent_run",
    "subagent_spawn",
    "subagent_wait",
}
_FAILED_EDIT_STAGNATION_TOOL_NAMES = {"fs_edit", "git_apply_patch", "fs_write"}
_SHELL_TOOL_NAMES = {
    "shell_run",
    "shell_background",
    "shell_service_status",
    "workspace_preview_start",
}
_SHELL_SERVICE_PROGRESS_TOOL_NAMES = {
    "shell_background",
    "workspace_preview_start",
}
_UNEXECUTED_TOOL_CALL_MARKUP_MARKERS = (
    "<tool_call",
    "</tool_call",
    "tool_calls",
    "<function_calls",
    "</function_calls",
)


def _exploration_attempt_outcome(success_count: int, failed_count: int) -> str:
    if success_count > 0 and failed_count > 0:
        return "mixed"
    if failed_count > 0:
        return "failed"
    if success_count > 0:
        return "successful"
    return "none"


def _one_shot_progress_fingerprint(text: str) -> str:
    normalized = normalize_for_matching(text)
    return re.sub(r"[^\w ]+", "", normalized, flags=re.UNICODE)


def _stagnation_detection_event_should_emit(detection_count: int, *, nudge_sent: bool) -> bool:
    """Whether the Nth stagnation detection of an episode should be recorded.

    Once stagnation locks in, the detector fires on every subsequent step, so a
    long stagnating turn used to log one near-identical event per step (50+ per
    session). Detections that actually send a nudge are always recorded;
    otherwise emission is spaced at power-of-two counts (1, 2, 4, 8, ...), so a
    stagnating turn logs O(log n) events with unchanged prompt behavior — the
    suppressed occurrences are summarized on the next emitted event.
    """

    if nudge_sent:
        return True
    if detection_count <= 0:
        return False
    return detection_count & (detection_count - 1) == 0


def _tool_call_retry_key(name: str, arguments: dict[str, Any]) -> str:
    try:
        payload = json.dumps(arguments, ensure_ascii=True, sort_keys=True)
    except TypeError:
        payload = json.dumps(str(arguments), ensure_ascii=True)
    return f"{name}:{payload}"


# The owl's own computer aims each step at the observation it was chosen from (a page's
# source_id, a screen's frame_id), and every new look gives a new one. Which observation a step
# was aimed at doesn't make it another step: the same typing or click aimed at a newer look is
# the same action again, so an owl that repeats it is held as repeating it.
OWN_COMPUTER_OBSERVATION_ARGUMENTS = frozenset({"source_id", "frame_id"})


def _without_defaults(arguments: dict[str, Any], parameters: Any) -> dict[str, Any]:
    """The arguments without those that only restate their parameter's declared default: a
    step that spells out a default is the same step as one that leaves it out."""
    properties = parameters.get("properties") if isinstance(parameters, dict) else None
    if not isinstance(properties, dict):
        return arguments
    return {
        key: value
        for key, value in arguments.items()
        if not (
            isinstance(properties.get(key), dict)
            and "default" in properties[key]
            and properties[key]["default"] == value
        )
    }


# A submission on the owl's own computer, whichever field, tool or key sends it.
OWN_COMPUTER_SUBMISSION = "\x00submit\x00" + "own-computer"


def _owl_submission_key(arguments: dict[str, Any], tool_metadata: Any) -> str | None:
    """The submission an owl's step on its own computer makes, when it sends what a field holds
    (owl_step_sends). Its identity is the computer, not the field: a page can put a new element
    in a field's place after a step, and the same form can be sent from another field, by its
    button or by a desktop key. So once a submission's outcome is unknown, no other is sent in
    that turn, by any tool."""
    if not (isinstance(tool_metadata, dict) and tool_metadata.get("owl_own_computer") is True):
        return None
    return OWN_COMPUTER_SUBMISSION if owl_step_sends(arguments) else None


OWL_RESULT_READER = "mcp__agents__tool_result_read"
# What every id the result cache never issues counts as: no other try can read it.
INVALID_RESULT_REFERENCE = "invalid-cache-reference"
# Failed reads of one saved result after which no other read of it is sent this turn.
OWL_READ_ATTEMPTS = 2


# What the reader opens: a result the Owls host saved (an r- id from its notice) or the session's
# own saved output (an artifact: handle).
_SAVED_RESULT_REFERENCE = re.compile(r"\br-[0-9a-f-]{36}|\bartifact:[0-9a-f]{20}\b")


def owl_saved_result_in(messages: list[Any]) -> bool:
    """Whether an owl's conversation holds a saved result its reader can open, or a call to the
    reader already. Until then the reader has nothing to read: offered anyway, a model calls it
    with an id it made up before answering."""
    for message in messages:
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls") or ():
            function = call.get("function") if isinstance(call, dict) else None
            name = (function or {}).get("name") if isinstance(function, dict) else None
            if (
                name or (call.get("name") if isinstance(call, dict) else None)
            ) == OWL_RESULT_READER:
                return True
        content = message.get("content")
        if not content:
            continue
        text = content if isinstance(content, str) else json.dumps(content, default=str)
        if _SAVED_RESULT_REFERENCE.search(text):
            return True
    return False


def owl_result_reference(name: str, arguments: dict[str, Any]) -> str | None:
    if not isinstance(arguments, dict):
        return None
    if name == OWL_RESULT_READER:
        value = arguments.get("id")
        if not owl_artifact_arguments(name, arguments) and not re.fullmatch(
            r"r-[0-9a-f-]{36}", str(value)
        ):
            return INVALID_RESULT_REFERENCE
    elif name == "session_artifact_read" and not arguments.get("list_handles"):
        value = arguments.get("handle") or arguments.get("locator")
    else:
        return None
    return value if isinstance(value, str) and value else None


def owl_artifact_arguments(name: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
    """Translate a session handle supplied to the Owl cache reader. An r- id
    always belongs to that cache. Never infer a filesystem path or a handle."""
    if name != OWL_RESULT_READER or not isinstance(arguments, dict):
        return None
    handle = arguments.get("id")
    if (
        not isinstance(handle, str)
        or not re.fullmatch(r"artifact:[0-9a-f]{20}", handle)
        or arguments.keys() - {"id", "offset"}
    ):
        return None
    return {"handle": handle, "offset": arguments.get("offset", 0)}


def _owl_step_key(
    name: str, arguments: dict[str, Any], tool_metadata: Any, parameters: Any = None
) -> str:
    """The identity of an owl's step: its tool and arguments, without the observation a tool of
    the owl's own computer was aimed at, and without arguments that restate a default."""
    if isinstance(arguments, dict):
        arguments = _without_defaults(arguments, parameters)
        if name == OWL_RESULT_READER:
            page = owl_artifact_arguments(name, arguments)
            if page is not None:
                # Count the same page once across both reader spellings.
                name = "session_artifact_read"
                arguments = page
        if name == "session_artifact_read" and arguments.get("offset") == 0:
            arguments = {key: value for key, value in arguments.items() if key != "offset"}
    # Both spellings dispatch the same write after review. Count them together
    # before examining a batch, and again when recording its actual outcome.
    if (
        host_schedule_tool(name, tool_metadata)
        and isinstance(arguments, dict)
        and arguments.get("when") == "schedule"
        and arguments.get("action") in ("review", "create")
    ):
        arguments = {**arguments, "action": "create"}
        if isinstance(target := arguments.get("for_bot_id"), str):
            arguments["for_bot_id"] = target.strip()
    if (
        isinstance(tool_metadata, dict)
        and tool_metadata.get("owl_own_computer") is True
        and isinstance(arguments, dict)
    ):
        arguments = {
            key: value
            for key, value in arguments.items()
            if key not in OWN_COMPUTER_OBSERVATION_ARGUMENTS
        }
    return _tool_call_retry_key(name, arguments)


OWN_COMPUTER_PLACE = "own-computer"


def _owl_step_place(tool_metadata: Any) -> str | None:
    """Where an owl's step acts: its own computer, or the connected server its tool belongs to.
    None for the Engine's own tools, which share no place a look could be taken of again."""
    if not isinstance(tool_metadata, dict):
        return None
    if tool_metadata.get("owl_own_computer") is True:
        return OWN_COMPUTER_PLACE
    server = tool_metadata.get("mcp_server_id") or tool_metadata.get("mcp_server")
    return f"mcp:{server}" if isinstance(server, str) and server else None


def _owl_step_reads(tool_metadata: Any, arguments: Any = None, grant: Any = None) -> bool:
    """Whether an owl's step only looks, as its tool declares it, or as the action of a built-in
    host tool that also has actions that change things (host_call_reads)."""
    return isinstance(tool_metadata, dict) and (
        tool_metadata.get("owl_observed_read") is True
        or tool_metadata.get("read_only_context") is True
        or host_call_reads(grant, tool_metadata, arguments)
    )


def _owl_job(field: str, tool_metadata: Any, result: Any, grant: Any) -> str | None:
    """The longer work a step's result speaks of (``waiting_for_job`` or ``ended_job``), only on
    the word of a server the host vouches for, through the Engine's own binding of that server."""
    from ...person_request import OwnComputerGrant

    server_id = result.get("server_id") if isinstance(result, dict) else None
    if (
        isinstance(grant, OwnComputerGrant)
        and isinstance(tool_metadata, dict)
        and tool_metadata.get("tool_type") == "mcp"
        and tool_metadata.get("mcp_server_id") == server_id
        and grant.vouches_completion(server_id)
    ):
        return result.get(field)
    return None


def _owl_step_waits(tool_metadata: Any, arguments: Any, result: Any, grant: Any) -> bool:
    """Whether a look only waited for longer work that isn't over yet: looking again repeats
    nothing, for as long as the server that runs the work says so."""
    return (
        _owl_step_reads(tool_metadata, arguments, grant)
        and _owl_job("waiting_for_job", tool_metadata, result, grant) is not None
    )


OwlLastAction = tuple[str, str | None]


def _owl_step_in_context(key: str, reads: bool, last: OwlLastAction | None) -> str:
    """A step as the repeat check counts it, in the context of the last action in its place.

    ``last`` is that action's key and the key of the different action before it. An action is
    counted after the last different action, so the same action again with nothing else done
    in between repeats it, and so does a loop of two actions. A look is counted after the last
    action and what that action followed, so the same look after a new search is a new look.
    """
    if last is None:
        return key
    last_key, before = last
    if reads:
        context: str | None = last_key if before is None else f"{last_key}\x00after\x00{before}"
    else:
        context = before if key == last_key else last_key
    return key if context is None else f"{key}\x00after\x00{context}"


def _owl_after_action(key: str, last: OwlLastAction | None) -> OwlLastAction:
    """The last action in a place once ``key`` was done there."""
    if last is None:
        return (key, None)
    return last if key == last[0] else (key, last[0])


class OwlOutcomes:
    """What an owl's actions on its own computer left undone or unseen this turn, as their results
    say it: entries typed but not sent (``submitted: false``) and not sent since, actions refused
    before anything was done with nothing done after them, and actions it hasn't looked at since.
    A command there says itself what came of it: it does nothing that was refused on the screen.
    They stay facts for the rest of the turn: an answer that says one happened, or what an unseen
    one led to, is sent back (agent/owl_outcome_check.py)."""

    def __init__(self) -> None:
        self.unsent: dict[str, UnconfirmedStep] = {}
        self.refused_steps: list[UnconfirmedStep] = []
        self._refused_commands: set[str] = set()
        self._unseen = UnseenSteps()
        self._unseen_steps: dict[str, UnconfirmedStep] = {}

    @property
    def refused(self) -> int:
        return len(self.refused_steps)

    def record(
        self,
        *,
        refused: bool,
        uncertain: bool,
        ok: bool,
        structured: Any,
        call_id: str = "",
        tool: str = "",
        arguments: Any = None,
        result: str = "",
        command: bool = False,
    ) -> None:
        """One action's result (never a look): ``refused`` before anything was done,
        ``uncertain`` when it may have gone through, ``ok`` when it succeeded."""
        arguments = arguments if isinstance(arguments, dict) else {}
        entry = arguments.get("text") if isinstance(arguments.get("text"), str) else ""
        if refused:
            self.refused_steps.append(
                UnconfirmedStep(call_id, tool, "refused_not_done", entry, result)
            )
            if command:
                self._refused_commands.add(call_id)
            return
        if not (ok or uncertain):
            return
        if command:
            self.refused_steps = [
                step for step in self.refused_steps if step.id not in self._refused_commands
            ]
            return
        # It went out: it is the latest action there, after any refused before it.
        self.refused_steps.clear()
        submitted = structured.get("submitted") if isinstance(structured, dict) else None
        if submitted is True or (submitted is None and owl_step_sends(arguments)):
            # A sending step went out (or may have): what was typed before it is sent, or its
            # outcome is unknown with this step's; it is no longer an entry known to be unsent.
            self.unsent.clear()
        elif ok and submitted is False:
            self.unsent[call_id] = UnconfirmedStep(call_id, tool, "typed_not_sent", entry, result)

    def follow(
        self,
        receipt: Mapping[str, Any],
        *,
        call_id: str,
        tool: str = "",
        arguments: Any = None,
        result: str = "",
        uncertain: bool = False,
    ) -> None:
        """What the host says a step was: one there to look at, or one that shows earlier ones.
        ``uncertain`` when it ended without saying whether it went out."""
        self._unseen.follow(call_id, receipt)
        if call_id in self._unseen.ids:
            entry = arguments.get("text") if isinstance(arguments, dict) else None
            self._unseen_steps[call_id] = UnconfirmedStep(
                call_id,
                tool,
                "outcome_unknown" if uncertain else "not_looked_at",
                entry if isinstance(entry, str) else "",
                result,
            )

    def undone(self) -> list[UnconfirmedStep]:
        """The steps whose own results say they did not happen, and that nothing redid."""
        return [*self.unsent.values(), *self.refused_steps]

    def unseen(self) -> list[UnconfirmedStep]:
        """The steps that went out, or may have, and that the owl hasn't looked at since."""
        return [self._unseen_steps[call_id] for call_id in self._unseen.ids]


def _exploration_similarity_key(name: str, arguments: dict[str, Any]) -> str:
    relevant_fields = (
        "path",
        "root_path",
        "cmd",
        "query",
        "pattern",
        "ref",
        "commit",
    )
    parts = [name]
    for key_name in relevant_fields:
        value = arguments.get(key_name)
        if value is None:
            continue
        parts.append(f"{key_name}={value}")
    return "|".join(parts)


def _edit_similarity_key(name: str, arguments: dict[str, Any]) -> str:
    path = str(arguments.get("path") or "").strip()
    source_path = str(arguments.get("source_path") or "").strip()
    destination_path = str(arguments.get("destination_path") or "").strip()
    ops = arguments.get("edits")
    op_names: list[str] = []
    if isinstance(ops, list):
        for raw in ops:
            if isinstance(raw, dict):
                op = raw.get("op")
                if isinstance(op, str):
                    op_names.append(op.strip())
    op_signature = ",".join(op_names[:5])
    return "|".join(
        [
            name,
            f"path={path}",
            f"source={source_path}",
            f"destination={destination_path}",
            f"ops={op_signature}",
        ]
    )


def _append_recent_exploration_path(
    *,
    paths: list[str],
    candidate: str | None,
    max_items: int = MAX_RECENT_EXPLORATION_PATHS,
) -> None:
    if not candidate:
        return
    normalized = candidate.strip()
    if not normalized or normalized == ".":
        return
    existing_idx = None
    for idx, item in enumerate(paths):
        if item.casefold() == normalized.casefold():
            existing_idx = idx
            break
    if existing_idx is not None:
        paths.pop(existing_idx)
    paths.append(normalized)
    if len(paths) > max_items:
        del paths[0 : len(paths) - max_items]


def _looks_like_unexecuted_tool_call_markup(text: str) -> bool:
    return contains_tool_call_markup(str(text or ""))


def _extract_successful_exploration_paths(
    *,
    root: Path,
    tool_name: str,
    arguments: dict[str, Any],
    result: dict[str, Any],
    max_items: int = MAX_POST_EXPLORE_ANCHOR_PATHS,
) -> list[str]:
    normalized_tool = tool_name.strip().lower()
    out: list[str] = []

    for key in ("path", "root_path"):
        value = arguments.get(key)
        if isinstance(value, str):
            normalized = _normalize_repo_relative_hint_path(root=root, raw=value)
            if normalized and not any(
                existing.casefold() == normalized.casefold() for existing in out
            ):
                out.append(normalized)
                if len(out) >= max_items:
                    return out

    if normalized_tool == "fs_list":
        result_root = _normalize_repo_relative_hint_path(
            root=root, raw=str(result.get("root") or "")
        )
        entries = result.get("entries")
        if isinstance(entries, list):
            for entry in entries[: max_items * 3]:
                if not isinstance(entry, dict):
                    continue
                rel = str(entry.get("path") or "")
                if not rel:
                    continue
                if result_root and result_root != ".":
                    combined = f"{result_root.rstrip('/')}/{rel.lstrip('./')}"
                else:
                    combined = rel
                normalized = _normalize_repo_relative_hint_path(root=root, raw=combined)
                if normalized and not any(
                    existing.casefold() == normalized.casefold() for existing in out
                ):
                    out.append(normalized)
                    if len(out) >= max_items:
                        return out

    if normalized_tool == "search_rg":
        matches = result.get("matches")
        if isinstance(matches, list):
            for match in matches[: max_items * 3]:
                if not isinstance(match, dict):
                    continue
                normalized = _normalize_repo_relative_hint_path(
                    root=root,
                    raw=str(match.get("path") or ""),
                )
                if normalized and not any(
                    existing.casefold() == normalized.casefold() for existing in out
                ):
                    out.append(normalized)
                    if len(out) >= max_items:
                        return out

    if normalized_tool == "subagent_run":
        subagent_result = str(result.get("result") or "")
        for candidate in _extract_repo_relative_paths_from_text(
            root=root,
            text=subagent_result,
            max_items=max_items,
        ):
            if any(existing.casefold() == candidate.casefold() for existing in out):
                continue
            out.append(candidate)
            if len(out) >= max_items:
                break

    return out


def _is_successful_subagent_run(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    status: str,
    result: dict[str, Any],
) -> bool:
    if tool_name.strip().lower() != "subagent_run":
        return False
    if status == "failed":
        return False
    return bool(str(result.get("subagent") or arguments.get("name") or "").strip())


def _subagent_orchestration_observations(
    *,
    tool_name: str,
    status: str,
    result: dict[str, Any] | None,
) -> dict[str, tuple[str, int]]:
    """Return typed background-run state observed by a successful tool call.

    Repository exploration and background-child coordination are different
    kinds of progress. This extracts the coordinator's structured lifecycle
    fields so the turn loop can detect a real state transition without trying
    to infer intent from prompt or report text.
    """

    if status == "failed" or not isinstance(result, dict) or result.get("error"):
        return {}

    normalized = _normal_tool_name(tool_name)
    observations: dict[str, tuple[str, int]] = {}
    if normalized == "subagent_spawn":
        if result.get("coalesced") is True:
            return observations
        run_id = str(result.get("run_id") or "").strip()
        if run_id:
            observations[run_id] = (
                str(result.get("state") or "spawned").strip().lower(),
                0,
            )
        return observations

    if normalized == "subagent_status":
        children = result.get("children")
        if not isinstance(children, list):
            return observations
        for child in children:
            if not isinstance(child, dict):
                continue
            run_id = str(child.get("run_id") or "").strip()
            if not run_id:
                continue
            raw_steps = child.get("steps_completed")
            steps = raw_steps if isinstance(raw_steps, int) and raw_steps >= 0 else 0
            observations[run_id] = (
                str(child.get("state") or "unknown").strip().lower(),
                steps,
            )
        return observations

    if normalized == "subagent_wait":
        results = result.get("results")
        if not isinstance(results, dict):
            return observations
        for raw_run_id, child_result in results.items():
            if not isinstance(child_result, dict):
                continue
            run_id = str(raw_run_id or child_result.get("run_id") or "").strip()
            if not run_id:
                continue
            raw_steps = child_result.get("steps_completed")
            steps = raw_steps if isinstance(raw_steps, int) and raw_steps >= 0 else 0
            observations[run_id] = (
                str(child_result.get("status") or "joined").strip().lower(),
                steps,
            )
    return observations


def _build_post_explore_bootstrap_nudge(*, anchor_paths: list[str]) -> str:
    message = _runtime_message("one_shot_post_explore_bootstrap_nudge")
    if anchor_paths:
        joined = ", ".join(anchor_paths[:MAX_POST_EXPLORE_ANCHOR_PATHS])
        message += " " + _runtime_message("one_shot_post_explore_bootstrap_targets", joined=joined)
    return message


def _tool_categories(tool_name: str) -> set[str]:
    metadata = get_builtin_tool_metadata(tool_name)
    if metadata is None:
        return set()
    return {str(category).strip().lower() for category in metadata.categories}


def _normal_tool_name(tool_name: str) -> str:
    return str(tool_name or "").strip().lower()


def _shell_cmd(arguments: dict[str, Any] | None) -> str:
    if not isinstance(arguments, dict):
        return ""
    return str(arguments.get("cmd") or arguments.get("command") or "").strip()


def _shell_exit_code(result: dict[str, Any] | None) -> int | None:
    if not isinstance(result, dict):
        return None
    value = result.get("exit_code")
    return value if isinstance(value, int) else None


def _shell_touched_paths(
    *,
    result: dict[str, Any] | None,
    touched_paths: Collection[str] | None,
) -> tuple[str, ...]:
    out: list[str] = []
    for raw in touched_paths or ():
        text = str(raw or "").strip()
        if text:
            out.append(text)
    if isinstance(result, dict):
        for key in (
            "touched_repo_paths",
            "material_touched_repo_paths",
            "verification_relevant_touched_paths",
        ):
            value = result.get(key)
            if isinstance(value, (list, tuple, set)):
                for raw in value:
                    text = str(raw or "").strip()
                    if text:
                        out.append(text)
    deduped: list[str] = []
    for item in out:
        if not any(existing.casefold() == item.casefold() for existing in deduped):
            deduped.append(item)
    return tuple(deduped)


def _shell_result_has_mutation_effect(
    *,
    result: dict[str, Any] | None,
    touched_paths: Collection[str] | None,
) -> bool:
    return bool(_shell_touched_paths(result=result, touched_paths=touched_paths))


def _shell_command_is_assertive_verification(
    *,
    cmd: str,
    result: dict[str, Any] | None,
) -> bool:
    if not cmd:
        return False
    if isinstance(result, dict) and (
        bool(result.get("trusted_shell_verification"))
        or bool(result.get("verification_evidence_allowed"))
    ):
        return True
    try:
        analysis = analyze_verification_command(cmd, trusted=False)
    except Exception:  # noqa: BLE001
        return False
    if analysis.rejection_reason:
        return False
    return analysis.evidentiary_capability == VerificationCommandEvidentiaryCapability.ASSERTIVE


def _shell_command_head(cmd: str) -> str:
    try:
        parts = shlex.split(cmd)
    except ValueError:
        return ""
    if not parts:
        return ""
    head = parts[0].rsplit("/", 1)[-1].casefold()
    if (
        head in {"python", "python3", "node"}
        and len(parts) >= 3
        and parts[1]
        in {
            "-m",
            "-c",
        }
    ):
        return f"{head} {parts[1]} {parts[2].casefold()}"
    return head


def _shell_command_is_low_value_exploration(cmd: str) -> bool:
    head = _shell_command_head(cmd)
    if not head:
        return True
    if head in {
        "awk",
        "cat",
        "cut",
        "env",
        "file",
        "find",
        "grep",
        "head",
        "ls",
        "pwd",
        "rg",
        "sed",
        "stat",
        "tail",
        "type",
        "wc",
        "which",
    }:
        return True
    return head.startswith(("python -c", "python3 -c", "node -c"))


def _shell_command_is_focused_progress(
    *,
    cmd: str,
    focused: bool,
    result: dict[str, Any] | None,
) -> bool:
    if not focused or not cmd:
        return False
    if _shell_command_is_low_value_exploration(cmd):
        return False
    exit_code = _shell_exit_code(result)
    return exit_code is None or exit_code == 0


def _is_shell_action_progress_tool(
    tool_name: str,
    *,
    arguments: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
    touched_paths: Collection[str] | None = None,
    focused: bool = False,
) -> bool:
    normalized = _normal_tool_name(tool_name)
    if normalized in _SHELL_SERVICE_PROGRESS_TOOL_NAMES:
        return True
    if normalized == "shell_service_status":
        return isinstance(result, dict) and bool(result.get("ready") or result.get("healthy"))
    if normalized != "shell_run":
        return False
    if _shell_result_has_mutation_effect(result=result, touched_paths=touched_paths):
        return True
    cmd = _shell_cmd(arguments)
    if _shell_command_is_assertive_verification(cmd=cmd, result=result):
        return True
    return _shell_command_is_focused_progress(cmd=cmd, focused=focused, result=result)


def _subagent_result_has_action_effect(
    *,
    result: dict[str, Any] | None,
    touched_paths: Collection[str] | None,
) -> bool:
    if touched_paths:
        return True
    if not isinstance(result, dict):
        return False
    candidates = [result]
    nested_results = result.get("results")
    if isinstance(nested_results, dict):
        candidates.extend(
            candidate for candidate in nested_results.values() if isinstance(candidate, dict)
        )
    for candidate in candidates:
        raw_effects = candidate.get("effects")
        effect_names = (
            {str(effect or "").strip().lower() for effect in raw_effects if str(effect or "")}
            if isinstance(raw_effects, (list, tuple, set))
            else set()
        )
        if effect_names & {"write_workspace", "run_commands", "external_write"}:
            return True
        if _shell_touched_paths(result=candidate, touched_paths=None):
            return True
    return False


def _is_subagent_action_progress_tool(
    tool_name: str,
    *,
    arguments: dict[str, Any] | None,
    result: dict[str, Any] | None,
    touched_paths: Collection[str] | None,
) -> bool:
    normalized = _normal_tool_name(tool_name)
    if normalized in _SUBAGENT_READ_CONTROL_TOOL_NAMES:
        return False
    if normalized == "subagent_spawn":
        workspace_view = str((arguments or {}).get("workspace_view") or "shared")
        return workspace_view.strip().lower() == "isolated"
    return _subagent_result_has_action_effect(
        result=result,
        touched_paths=touched_paths,
    )


def _is_action_progress_tool(
    tool_name: str,
    *,
    arguments: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
    touched_paths: Collection[str] | None = None,
    focused: bool = False,
) -> bool:
    normalized = _normal_tool_name(tool_name)
    if normalized in (_SUBAGENT_READ_CONTROL_TOOL_NAMES | _SUBAGENT_EFFECT_CLASSIFIED_TOOL_NAMES):
        return _is_subagent_action_progress_tool(
            normalized,
            arguments=arguments,
            result=result,
            touched_paths=touched_paths,
        )
    if normalized in _SHELL_TOOL_NAMES:
        return _is_shell_action_progress_tool(
            normalized,
            arguments=arguments,
            result=result,
            touched_paths=touched_paths,
            focused=focused,
        )
    categories = _tool_categories(tool_name)
    if categories:
        return bool(categories & _ACTION_PROGRESS_TOOL_CATEGORIES)
    return normalized in _ACTION_PROGRESS_FALLBACK_TOOL_NAMES


def _is_exploration_only_tool(
    tool_name: str,
    *,
    arguments: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
    touched_paths: Collection[str] | None = None,
    focused: bool = False,
) -> bool:
    normalized = _normal_tool_name(tool_name)
    if (
        normalized == "subagent_wait"
        and isinstance(result, dict)
        and result.get("wait_pending") is True
        and result.get("results") == {}
        and not result.get("error")
    ):
        # A scheduler wait that returns no report is coordination, not another
        # repository read. It also earns no action or lifecycle progress; those
        # classifiers still require observed effects or a state transition.
        return False
    if normalized in (_SUBAGENT_READ_CONTROL_TOOL_NAMES | _SUBAGENT_EFFECT_CLASSIFIED_TOOL_NAMES):
        return not _is_action_progress_tool(
            normalized,
            arguments=arguments,
            result=result,
            touched_paths=touched_paths,
            focused=focused,
        )
    if normalized in _SHELL_TOOL_NAMES:
        return not _is_shell_action_progress_tool(
            normalized,
            arguments=arguments,
            result=result,
            touched_paths=touched_paths,
            focused=focused,
        )
    categories = _tool_categories(tool_name)
    if categories:
        if categories & _ACTION_PROGRESS_TOOL_CATEGORIES:
            return False
        return bool(categories & _EXPLORATION_TOOL_CATEGORIES)
    return normalized in _EXPLORATION_FALLBACK_TOOL_NAMES


def _is_failed_edit_stagnation_tool(tool_name: str) -> bool:
    return tool_name.strip().lower() in _FAILED_EDIT_STAGNATION_TOOL_NAMES
