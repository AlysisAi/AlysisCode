"""Bounded GLM Coding Plan comparison: direct bot vs parent + retained AlysisCode.

Uses the unchanged multi-file artifact from the earlier pilot as an existing repo.
Both routes receive the same exact requests and context. The delegated route adds
one persistent child plus parent briefing/review; all calls share the same budget.
This is research, not a production Bots route or a causal isolation of delegation.

The live run executed the child's commands and the grading checks through Docker
Desktop. It went with the Docker sandbox; the shared helpers below stay for the
other live checks and the recorded study's tests until old Owls is removed.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
FIXTURE = ROOT / "scripts/qa/fixtures/bots_coding_context"
MODEL = "glm-5.3-flash"
PROFILE = "zai-coding-plan"
CONTEXT = """Project decisions from our earlier conversation: This is Aster Notes,
an offline tool for translators. Keep Python standard library only and no network.
Keep stored values exactly, including Unicode and whitespace. Client search uses NFC
and casefolded literal substrings, not SQL wildcards. Imports stay atomic with identical
duplicates as no-ops. For safety, exports must refuse existing destinations; we have
not approved overwriting files. Preserve these decisions across follow-ups."""
TASKS = [
    """Work in this existing repository. A valid JSONL record containing U+0085,
U+2028 or U+2029 inside a JSON string currently fails import as malformed JSON. Reproduce
and fix this regression without changing its text or weakening validation/atomicity.
Also implement the export safety decision from our earlier conversation. Update tests
and README and run the complete test suite. Finish with the changes, evidence and any
limitations, and recall the product name and its offline/dependency decisions.""",
    """Change the export decision: add an explicit --force option to export that
atomically replaces an existing destination only after the complete new UTF-8 JSONL
file is written successfully. Default export must still refuse existing destinations.
A write failure must preserve the old destination exactly and remove temporary output.
Keep the same output directory for temporary replacement files. Preserve filtering,
Unicode, import behavior and all other earlier decisions. Update tests and README,
run the full suite, then state the changed decision and remaining product constraints.""",
]


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def validate_plan(profile):
    from alysis_code.provider_url import known_provider_key_from_base_url

    if (
        profile is None
        or profile.protocol != "openai_compat"
        or known_provider_key_from_base_url(profile.base_url) != "zai_coding_plan"
        or urlsplit(profile.base_url).scheme != "https"
        or urlsplit(profile.base_url).username is not None
        or urlsplit(profile.base_url).query
    ):
        raise RuntimeError("Saved Z.ai Coding Plan endpoint required; no fallback.")


class StudyCallAllowanceReached(RuntimeError):
    pass


class StudyProviderFailure(RuntimeError):
    pass


class StudyReportToolCallRejected(RuntimeError):
    pass


class Budget:
    def __init__(self, checkpoint, *, max_calls=12, total_calls=24, enforce_phases=False):
        self.records = []
        self.stage = 0
        self.stage_calls = 0
        self.max_calls = max_calls
        self.total_calls = total_calls
        self.provider_failed = False
        self.deadline = time.monotonic() + 900
        self.checkpoint = checkpoint
        self.enforce_phases = enforce_phases

    def wrap(self, client, phase):
        original = client.chat

        def chat(**kwargs):
            reporting = phase in {"child_report", "parent_report"}
            if self.enforce_phases:
                reserve = 1 if phase == "child_report" else 0 if phase == "parent_report" else 2
            else:
                reserve = 2 if phase == "child" else 0
            limit = self.max_calls - reserve
            if self.provider_failed or time.monotonic() >= self.deadline:
                raise RuntimeError("Study provider failed or deadline reached; no further calls.")
            remaining = min(limit - self.stage_calls, self.total_calls - len(self.records))
            if reporting:
                # One report per actor per stage, including language-rewrite requests.
                remaining = min(remaining, 1)
                if any(r["stage"] == self.stage and r["phase"] == phase for r in self.records):
                    remaining = 0
            if remaining <= 0:
                raise StudyCallAllowanceReached("Shared study call allowance reached.")
            allowance = (
                f"Study call allowance: {remaining} model calls remain for your {phase} phase, "
                "including this call. This is a hard limit, shared across parent and child. "
                + (
                    "Execution leaves one child-summary and one parent-report call reserved. "
                    if self.enforce_phases
                    else "Child work leaves two calls reserved for parent inspection and reporting. "
                )
                + "Prioritize implementing and verifying the current request, then report actual "
                "results and unfinished work. On your last call, return a final report without "
                "tool calls. Do not claim unverified work is complete."
            )
            # Ephemeral coordinator context: keep saved histories and tool pairing intact.
            kwargs["messages"] = [
                *kwargs.get("messages", []),
                {"role": "system", "content": allowance},
            ]
            self.stage_calls += 1
            kwargs["max_tokens"] = min(kwargs.get("max_tokens") or 3000, 3000)
            kwargs["stream"] = False
            if reporting:
                kwargs["tools"] = None
            record = {
                "stage": self.stage,
                "phase": phase,
                "status": "started",
                "allowance_including_this_call": remaining,
            }
            self.records.append(record)
            self.checkpoint()
            started = time.monotonic()
            try:
                response = original(**kwargs)
            except BaseException as exc:
                self.provider_failed = True
                record.update(status="unconfirmed", seconds=time.monotonic() - started)
                self.checkpoint()
                if not isinstance(exc, Exception):
                    raise
                # The engine can persist finalization errors; never pass private diagnostics.
                raise StudyProviderFailure("Study provider attempt failed; no retry.") from None
            record.update(
                status="completed",
                seconds=time.monotonic() - started,
                usage=asdict(response.usage) if response.usage else None,
                tools=[call.name for call in response.tool_calls],
            )
            self.checkpoint()
            if reporting and response.tool_calls:
                raise StudyReportToolCallRejected("Tools are unavailable in the report phase.")
            return response

        return chat


def run_child_request(child, request):
    """Return failures to the parent without replay or stale assistant text."""
    first_message = len(child.messages)
    try:
        exit_code = child.run_turn(request)
    except Exception as exc:
        return {"exit_code": 1, "error_type": type(exc).__name__, "outcome": None, "report": None}
    last = next(
        (
            m.get("content", "")
            for m in reversed(child.messages[first_message:])
            if m.get("role") == "assistant" and not m.get("tool_calls")
        ),
        "",
    )
    return {"exit_code": exit_code, "outcome": child.last_turn_outcome, "report": last}


def run_child_with_report(child, request, report_chat):
    """Salvage a capped turn's report, never replay or relabel its incomplete work."""
    first_event = len(child.store.events_snapshot())
    result = run_child_request(child, request)
    if result.get("error_type") == "StudyCallAllowanceReached":
        result["outcome"] = child.last_turn_outcome
        execute_chat = child.client.chat
        child.client.chat = report_chat
        try:
            result["report"] = child._emit_forced_final_summary_before_termination(
                reason="study_call_allowance",
                termination_cause="The shared study execution-call allowance was exhausted. Work remains incomplete.",
                termination_kind="other",
                max_steps=None,
            )
        finally:
            child.client.chat = execute_chat
    finals = [
        e["payload"]
        for e in child.store.events_snapshot()[first_event:]
        if e.get("type") == "final"
    ]
    result["report_source"] = (
        ("runtime_fallback" if finals and finals[-1].get("internal_fallback") else "model")
        if finals
        else "unconfirmed"
    )
    return result


def turn_passed(turn, *, delegated):
    return bool(
        turn["finished"]
        and str(turn.get("reply") or "").strip()
        and not turn.get("error_type")
        and turn["independent_checks"]["exit_code"] == 0
        and turn["repository_tests"]["exit_code"] == 0
        and (
            not delegated
            or (
                turn["delegations"]
                and turn["reviews"]
                and turn["delegations"][0].get("exit_code") == 0
                and all(
                    review["tests"]["exit_code"] == 0 and review["diff"]["exit_code"] == 0
                    for review in turn["reviews"]
                )
            )
        )
    )


def require_complete_tool_history(messages):
    """Reject missing/duplicate results rather than inventing or replaying them."""
    pending = set()
    for message in messages:
        if message.get("role") == "tool":
            call_id = message.get("tool_call_id")
            if call_id not in pending:
                raise ValueError("Unpaired saved tool result.")
            pending.remove(call_id)
        else:
            if pending:
                raise ValueError("Missing saved tool result.")
            calls = message.get("tool_calls") or []
            ids = [call.get("id") for call in calls]
            if any(not value for value in ids) or len(set(ids)) != len(ids):
                raise ValueError("Invalid saved tool call IDs.")
            pending.update(ids)
    if pending:
        raise ValueError("Missing saved tool result.")


def load_continuation(source):
    """Admit only a local, confirmed allowance stop with complete source history."""
    from alysis_code.cli_impl.commands.chat_resume_helpers import _load_chat_resume_messages

    source = source.resolve(strict=True)
    if source.parent != (ROOT / "reports").resolve():
        raise ValueError("Continuation must come from this checkout's study reports.")
    previous = json.loads((source / "report.json").read_text())
    requests = json.loads((source / "requests.json").read_text())
    turns = previous.get("turns", [])
    if (
        previous.get("arm") != "delegated"
        or previous.get("profile") != PROFILE
        or previous.get("model") != MODEL
        or previous.get("reasoning_effort") != "low"
        or previous.get("passed") is not False
        or previous.get("live_model") is not True
        or len(turns) != 1
        or turns[0].get("stage") != 1
        or not turns[0].get("finished")
        or len(turns[0].get("delegations", [])) != 1
        or turns[0]["delegations"][0].get("error_type") != "StudyCallAllowanceReached"
        or not previous.get("provider_calls")
        or any(call.get("status") != "completed" for call in previous["provider_calls"])
        or requests != {"context": CONTEXT, "tasks": TASKS}
        or previous.get("fixture_hashes") != fixture_hashes()
    ):
        raise ValueError("Continuation requires the matching, confirmed partial study.")
    workspace = (source / "workspace").resolve(strict=True)
    if workspace != source / "workspace" or Path(previous["workspace"]).resolve() != workspace:
        raise ValueError("Saved workspace does not match its study.")
    # These study files are synthetic data. Do not follow links outside the artifact.
    if any(path.is_symlink() for path in workspace.rglob("*")):
        raise ValueError("Study workspace must not contain symlinks.")
    parent = json.loads((source / "parent-messages.json").read_text())
    transcripts = list((source / "sessions").glob("*.jsonl"))
    if len(transcripts) != 1:
        raise ValueError("Expected exactly one child transcript.")
    synthesized = []
    child = _load_chat_resume_messages(transcripts[0], synthesized_tool_results=synthesized)
    if (
        synthesized
        or not child
        or not parent
        or parent[-1].get("role") != "assistant"
        or parent[-1].get("content") != turns[0].get("reply")
    ):
        raise ValueError("Complete parent and child transcripts are required; no replay.")
    require_complete_tool_history(parent)
    require_complete_tool_history(child)
    files = [
        source / "report.json",
        source / "requests.json",
        source / "parent-messages.json",
        transcripts[0],
    ]
    return {
        "source": source,
        "workspace": workspace,
        "parent": parent,
        "child": child,
        "provenance": {
            "source": str(source),
            "kind": "restored_history_in_new_session_and_workspace_copy",
            "original_passed": previous["passed"],
            "original_calls": len(previous["provider_calls"]),
            "restored_parent_messages": len(parent),
            "restored_child_messages": len(child),
            "synthesized_tool_results": 0,
            "source_hashes": {
                str(path.relative_to(source)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in files
            },
            "workspace_hashes": {
                str(path.relative_to(workspace)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in workspace.rglob("*")
                if path.is_file()
                and not {".git", "__pycache__"}.intersection(path.relative_to(workspace).parts)
                and path.suffix != ".pyc"
            },
        },
    }


def fixture_hashes():
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in FIXTURE.iterdir() if p.is_file()
    }
