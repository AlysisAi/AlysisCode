from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..ide.protocol import redact_secrets
from ..kept_output import start_and_end
from ..message_redaction import HIDDEN_IN_COPY, redact_json_text
from ..private_artifact_io import _atomic_private_write_text
from ..session_artifacts import SessionArtifactLayout
from ..tools.artifacts import DEFAULT_SESSION_ARTIFACT_READ_BYTES
from ..tools.registry import summarize_tool_output_chunk

# Of a value beside a stored text, such as the pages left or a note on how to go on.
MAX_KEPT_VALUE_CHARS = 1_000
# What a document says, unlike what a change to one reports.
_DOCUMENT_READ_STATUSES = frozenset({"read", "searched", "extracted", "inspected", "compared"})


@dataclass(frozen=True)
class OffloadResult:
    content_for_message: str
    offloaded: bool
    transcript_shaped: bool
    artifact_locator: str | None
    artifact_fs_path: str | None
    artifact_readable_via_fs: bool
    artifact_location: str | None
    original_chars: int
    preview_chars: int
    message_chars: int
    error: str | None = None


def _safe_component(raw: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]", "_", raw.strip())
    return clean or "x"


def _truncated_preview(content: str, limit: int) -> tuple[str, int]:
    if limit <= 0:
        return ("", 0)
    if len(content) <= limit:
        return (content, len(content))
    return (content[:limit] + "...(truncated)", limit)


def _path_is_under_root(*, path: Path, root: Path | None) -> bool:
    if root is None:
        return False
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


class ToolOutputOffloader:
    def __init__(
        self,
        *,
        artifact_layout: SessionArtifactLayout,
        workspace_root: Path | None,
        threshold_chars: int,
        preview_chars: int,
        workspace_artifacts_enabled: bool = True,
        document_room: Callable[[], int] | None = None,
    ) -> None:
        self._artifact_layout = artifact_layout
        self._session_artifact_root = artifact_layout.filesystem_root.resolve()
        self._workspace_root = workspace_root.resolve() if workspace_root is not None else None
        self._threshold_chars = max(1, int(threshold_chars))
        self._preview_chars = max(1, int(preview_chars))
        # How many bytes of documents one round of tool calls may bring whole, and how many bytes
        # of saved pages stay in the history.
        self._document_room = document_room
        self._document_bytes = 0
        # Retained for constructor compatibility; artifacts always follow the
        # session store, including when that store is outside the workspace.
        _ = workspace_artifacts_enabled

    def _transcript_shape_threshold_chars(self) -> int:
        return self._threshold_chars

    def _storage_layout(self) -> SessionArtifactLayout:
        return self._artifact_layout

    @property
    def artifact_root(self) -> Path:
        """Session-scoped root containing offloaded outputs."""

        return self._storage_layout().filesystem_root.resolve()

    def project_completed_artifact_reads(
        self, messages: list[dict[str, Any]], *, current_user_message: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Keep the latest pages and documents in model history after a turn, and notes of the rest.

        A model that no longer sees what it read takes its own right answer back, so they stay
        while there is room for them. The room is that of the model in use now: a chat that goes
        on with a smaller one still fits.
        """
        boundary = next(
            (index for index, message in enumerate(messages) if message is current_user_message),
            None,
        )
        if boundary is None:
            return messages

        projected = list(messages)
        pages: list[tuple[int, int, str]] = []
        shortened = {
            "session_artifact_read": self._artifact_read_reference,
            "document_operation": self._document_note,
        }
        reading: dict[str, str] = {}
        for index, message in enumerate(messages[:boundary]):
            if message.get("role") == "assistant":
                calls = message.get("tool_calls")
                reading = (
                    {
                        call["id"]: call["function"]["name"]
                        for call in calls
                        if isinstance(call, dict)
                        and isinstance(call.get("id"), str)
                        and isinstance(call.get("function"), dict)
                        and call["function"].get("name") in shortened
                    }
                    if isinstance(calls, list)
                    else {}
                )
                continue
            call_id = message.get("tool_call_id")
            if (
                message.get("role") == "tool"
                and isinstance(call_id, str)
                and (name := reading.pop(call_id, None))
            ):
                content = message.get("content")
                if isinstance(content, str) and len(content) >= self._threshold_chars:
                    brief = shortened[name](content)
                    if brief is not None:
                        size = len(content.encode("utf-8", errors="replace"))
                        pages.append((index, size, brief))
        room = self._document_room() if self._document_room is not None else 0
        for index, size, brief in reversed(pages):
            room -= size
            if room < 0:
                projected[index] = {**messages[index], "content": brief}
        return projected

    def _document_note(self, content: str) -> str | None:
        try:
            result = json.loads(content)
        except ValueError:
            return None
        if (
            not isinstance(result, dict)
            or result.get("status") not in _DOCUMENT_READ_STATUSES
            or result.get("offloaded")
        ):
            return None
        kept = {
            key: value
            for key, value in result.items()
            if len(json.dumps(value, ensure_ascii=False)) <= self._preview_chars // 4
        }
        kept["left_out"] = (
            "You read this earlier in the conversation. Its text was taken out of this message to "
            "make room, and what you answered from it still holds. Read the same part again when "
            "you need its words."
        )
        return json.dumps(kept, ensure_ascii=False)

    def _artifact_read_reference(self, content: str) -> str | None:
        try:
            page = json.loads(content)
        except ValueError:
            return None
        if not isinstance(page, dict) or page.get("encoding") != "utf-8-replace":
            return None
        body, locator = page.get("content"), page.get("locator")
        offset, read_limit = page.get("offset"), page.get("max_bytes")
        if (
            not isinstance(body, str)
            or len(body) <= self._preview_chars
            or not isinstance(locator, str)
            or type(offset) is not int
            or offset < 0
            or type(read_limit) is not int
            or read_limit <= 0
        ):
            return None
        try:
            if not self._artifact_layout.resolve_locator(locator).is_file():
                return None
        except (OSError, RuntimeError, ValueError):
            return None
        page.pop("content")
        page.pop("truncated", None)
        # A model takes what stands here for all it ever got. Shown only the beginning, it told the
        # person that its right answer from the full text was made up. So nothing of the text
        # stays, and the first words say that it was read.
        page = {
            "note": (
                f"You received and read all {page.get('bytes_returned', len(body))} bytes of this "
                "range here before you wrote your next message, and what you said from them came "
                "from the full text. They were removed from this history afterwards to save "
                "space. Use session_artifact_read with artifact_read to read them again."
                + (
                    f" The content goes on after this range, from offset {page['next_offset']}."
                    if page.get("has_more") and page.get("next_offset")
                    else ""
                )
            ),
            **page,
            "artifact_read": {"locator": locator, "offset": offset, "max_bytes": read_limit},
        }
        reference = json.dumps(page, ensure_ascii=False)
        return reference if len(reference) < len(content) else None

    @staticmethod
    def _full_output_guidance(
        *,
        original_chars: int,
        preview_chars: int,
        artifact_locator: str | None,
        fs_read_path: str | None,
        artifact_readable_via_fs: bool,
        artifact_location: str | None,
        secrets_hidden: bool,
    ) -> str:
        readable_path = str(fs_read_path or artifact_locator or "").strip()
        hidden = f" {HIDDEN_IN_COPY}" if secrets_hidden else ""
        if artifact_locator:
            return (
                f"Truncated to {preview_chars} of {original_chars} chars. "
                f"Full output saved as {artifact_locator}; use session_artifact_read "
                f"with that locator.{hidden}"
            )
        if artifact_readable_via_fs and readable_path:
            return (
                f"Truncated to {preview_chars} of {original_chars} chars. "
                f"Full output saved to {artifact_location or 'workspace_root'} at "
                f"{readable_path} - use fs_read on that path to view all of it.{hidden}"
            )
        return (
            f"Truncated to {preview_chars} of {original_chars} chars; the rest is not "
            "readable via fs. Re-run the command narrowed (grep/head/sed/awk) to get "
            "the specific slice you need."
        )

    def _build_transcript_stub(
        self,
        *,
        tool_name: str,
        tool_call_id: str,
        step: int,
        content_json: str,
        original_chars: int,
        preview_text: str,
        preview_chars: int,
        offloaded: bool,
        transcript_shaped: bool,
        artifact_locator: str | None = None,
        artifact_handle: str | None = None,
        artifact_saved: bool = False,
        artifact_readable_via_fs: bool = False,
        artifact_location: str | None = None,
        fs_read_path: str | None = None,
        secrets_hidden: bool = False,
        error: str | None = None,
        continuation_metadata: dict[str, Any] | None = None,
    ) -> str:
        file_preview = None
        if tool_name in {"fs_read", "fs_read_lines"}:
            try:
                parsed = json.loads(content_json)
                if isinstance(parsed, dict) and isinstance(parsed.get("content"), str):
                    file_preview = parsed["content"][: self._preview_chars]
            except (ValueError, TypeError):
                pass
        if file_preview is not None:
            preview_text = file_preview
            preview_chars = len(file_preview)
        payload: dict[str, Any] = {
            "tool": tool_name,
            "tool_call_id": tool_call_id,
            "step": step,
            "offloaded": bool(offloaded),
            "summary": str(redact_secrets(summarize_tool_output_chunk(tool_name, content_json))),
            "preview": str(redact_secrets(preview_text)),
            "preview_chars": preview_chars,
            "original_chars": original_chars,
            "content_truncated": original_chars > preview_chars,
            "raw_saved_in_session_log": False,
        }
        if file_preview is not None:
            payload["preview_format"] = "file_content"
            payload["preview_utf8_bytes"] = len(
                str(payload["preview"]).encode("utf-8", errors="surrogatepass")
            )
        if transcript_shaped and not offloaded:
            payload["transcript_shaped"] = True
        if continuation_metadata:
            payload.update(continuation_metadata)
        if offloaded:
            payload["artifact_locator"] = artifact_locator
            if artifact_handle:
                payload["artifact_handle"] = artifact_handle
                payload["artifact_reader"] = "session_artifact_read"
                payload["artifact_read"] = {"handle": artifact_handle}
            payload["artifact_saved"] = artifact_saved
            payload["artifact_readable_via_fs"] = artifact_readable_via_fs
            payload["artifact_location"] = artifact_location
            if artifact_readable_via_fs and fs_read_path:
                payload["fs_read_path"] = fs_read_path
        if original_chars > preview_chars:
            payload["full_output"] = self._full_output_guidance(
                original_chars=original_chars,
                preview_chars=preview_chars,
                artifact_locator=artifact_locator,
                fs_read_path=fs_read_path,
                artifact_readable_via_fs=artifact_readable_via_fs,
                artifact_location=artifact_location,
                secrets_hidden=secrets_hidden,
            )
        if error:
            payload["error"] = str(redact_secrets(error))
        # Written as it is: escaping makes text in most scripts several times longer
        # than the output it stands for, and the model has to read through it.
        stub = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return stub.encode("utf-8", errors="replace").decode("utf-8")

    def _artifact_path(self, *, tool_name: str, tool_call_id: str, step: int) -> Path:
        safe_tool = _safe_component(tool_name)
        safe_call_id = _safe_component(tool_call_id)
        filename = f"step{max(0, int(step))}_{safe_tool}_{safe_call_id}.json"
        storage_layout = self._storage_layout()
        storage_root = storage_layout.filesystem_root.resolve()
        candidate = storage_layout.artifact_fs_path("tool_outputs", filename)
        candidate.parent.resolve().relative_to(storage_root)
        if candidate.is_symlink():
            raise ValueError("tool output artifact path cannot be a symlink")
        return candidate

    def _command_preview(self, result: Any) -> tuple[str, int] | None:
        """What a command printed, with its end: errors and totals stand there."""
        if not isinstance(result, dict) or not isinstance(result.get("stdout"), str):
            return None
        room = self._preview_chars if result.get("exit_code") == 0 else 2 * self._preview_chars
        rest = {key: value for key, value in result.items() if key not in {"stdout", "stderr"}}
        left = room - len(json.dumps(rest, ensure_ascii=False))
        # With next to no room the line about what is missing would take most of it.
        if left < max(room // 2, 200):
            return None
        errors, _ = start_and_end(str(result.get("stderr") or ""), max_chars=left // 2)
        printed, _ = start_and_end(result["stdout"], max_chars=max(left // 2, left - len(errors)))
        shown = json.dumps({**rest, "stdout": printed, "stderr": errors}, ensure_ascii=False)
        return shown, len(shown)

    def start_round(self) -> None:
        """The tool calls of one model reply share the room for documents."""
        self._document_bytes = 0

    def _reaches_the_model_whole(self, tool_name: str, result: Any, content_json: str) -> bool:
        """Whether what was read is given whole, not as its beginning with a stored copy.

        A preview hid all but the first page of an ordinary contract. The rest came in pieces that
        left the history after the turn, and the model then took back what it had read there.
        Part of a text file is as long as the model asked for, and a check has shortened its own
        output. When one page of the stored copy would hold all of it, storing it saves nothing
        and costs one more request.
        """
        if self._document_room is None or not isinstance(result, dict):
            return False
        size = len(content_json.encode("utf-8", errors="replace"))
        if tool_name == "document_operation":
            if result.get("status") not in _DOCUMENT_READ_STATUSES:
                return False
        elif (
            tool_name not in {"fs_read", "verify_run"} or size > DEFAULT_SESSION_ARTIFACT_READ_BYTES
        ):
            return False
        if self._document_bytes + size > self._document_room():
            return False
        self._document_bytes += size
        return True

    def maybe_offload(
        self,
        *,
        tool_name: str,
        tool_call_id: str,
        step: int,
        result: Any,
        content_json: str,
    ) -> OffloadResult:
        original_chars = len(content_json)
        continuation_metadata = None
        if isinstance(result, dict) and result.get("truncated") is True:
            continuation_metadata = {
                key: result.get(key)
                for key in ("total_lines", "returned_range", "next_range")
                if key in result
            }
        if isinstance(result, dict) and "rest_of_file" in result:
            continuation_metadata = {
                **(continuation_metadata or {}),
                "rest_of_file": result["rest_of_file"],
            }
        if tool_name == "git_diff" and isinstance(result, dict):
            # Preserve pagination even when a diff page is stored as an artifact,
            # including next_offset=None on the final page.
            continuation_metadata = {
                key: result[key]
                for key in ("diff_id", "offset", "next_offset", "total_chars")
                if key in result
            }
        if tool_name == "memory_read" and isinstance(result, dict):
            continuation_metadata = {
                key: result[key]
                for key in ("generation", "next_cursor", "next_offset", "total", "general_total")
                if key in result
            }
        if tool_name == "document_operation" and isinstance(result, dict):
            # The text of a long file is stored. What says how to go on (the pages left, the ones
            # to look at, the files inside) comes after it and would be cut off with it.
            continuation_metadata = {
                key: value
                for key, value in result.items()
                if len(json.dumps(value, ensure_ascii=False, default=str)) <= MAX_KEPT_VALUE_CHARS
            }
        if tool_name in {
            "embedded_browser_open",
            "embedded_browser_read",
            "embedded_browser_navigate",
            "embedded_browser_back",
            "embedded_browser_forward",
            "embedded_browser_reload",
            "embedded_browser_snapshot",
            "embedded_browser_click",
            "embedded_browser_type",
            "embedded_browser_select",
            "embedded_browser_scroll",
            "embedded_browser_key",
        } and isinstance(result, dict):
            # A stored page still needs its tab and cursor visible to the model,
            # so it can continue reading without opening the wrong tab or restarting.
            continuation_metadata = {
                key: result[key]
                for key in (
                    "tab_id",
                    "title",
                    "url",
                    "next_offset",
                    "snapshot_id",
                    "viewport",
                    "focused_ref",
                )
                if key in result
            }
        if (
            tool_name.startswith("embedded_browser_")
            and continuation_metadata is not None
            and isinstance(result, dict)
            and isinstance(result.get("elements"), list)
        ):
            # Keep observed control refs usable after page text is offloaded. Never
            # synthesize refs or shorten option values, which would change targets.
            controls = []
            for element in result["elements"][:20]:
                if not isinstance(element, dict):
                    continue
                control = {
                    key: element[key]
                    for key in (
                        "ref",
                        "role",
                        "name",
                        "bounds",
                        "editable",
                        "disabled",
                        "checked",
                        "type",
                        "input_type",
                    )
                    if key in element
                }
                if len(json.dumps([*controls, control], ensure_ascii=False)) > 3500:
                    break
                with_options = {
                    **control,
                    **{key: element[key] for key in ("options", "value") if key in element},
                }
                if len(json.dumps([*controls, with_options], ensure_ascii=False)) <= 3500:
                    control = with_options
                elif "options" in element or "value" in element:
                    control["details_omitted"] = True
                if len(json.dumps([*controls, control], ensure_ascii=False)) > 3500:
                    break
                controls.append(control)
            continuation_metadata["elements"] = controls
            continuation_metadata["elements_truncated"] = len(controls) < len(result["elements"])
            continuation_metadata["element_details"] = (
                "Use these observed refs with snapshot_id. Read the linked artifact for omitted controls or option values; never guess them."
            )
        preview_text, preview_chars = self._command_preview(result) or _truncated_preview(
            content_json, self._preview_chars
        )
        shape_threshold_chars = self._transcript_shape_threshold_chars()
        if original_chars < shape_threshold_chars or self._reaches_the_model_whole(
            tool_name, result, content_json
        ):
            return OffloadResult(
                content_for_message=content_json,
                offloaded=False,
                transcript_shaped=False,
                artifact_locator=None,
                artifact_fs_path=None,
                artifact_readable_via_fs=False,
                artifact_location=None,
                original_chars=original_chars,
                preview_chars=preview_chars,
                message_chars=original_chars,
                error=None,
            )

        if original_chars < self._threshold_chars:
            content_for_message = self._build_transcript_stub(
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                step=step,
                content_json=content_json,
                original_chars=original_chars,
                preview_text=preview_text,
                preview_chars=preview_chars,
                offloaded=False,
                transcript_shaped=True,
                continuation_metadata=continuation_metadata,
            )
            return OffloadResult(
                content_for_message=content_for_message,
                offloaded=False,
                transcript_shaped=True,
                artifact_locator=None,
                artifact_fs_path=None,
                artifact_readable_via_fs=False,
                artifact_location=None,
                original_chars=original_chars,
                preview_chars=preview_chars,
                message_chars=len(content_for_message),
                error=None,
            )

        try:
            artifact_abs = self._artifact_path(
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                step=step,
            )
            artifact_abs.parent.mkdir(parents=True, exist_ok=True)
            # Read again only through tools that hide secrets, or, in a project that holds the
            # chat's folder, as an ordinary file. Hidden here, a page that begins in the middle
            # of a key has no rest of it to show.
            stored_json = redact_json_text(content_json, by_name=True)
            payload = {
                "schema_version": 1,
                "tool_name": tool_name,
                "tool_call_id": tool_call_id,
                "step": step,
                "content_json": stored_json,
            }
            _atomic_private_write_text(
                artifact_abs,
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                containment_root=(
                    self._workspace_root
                    if _path_is_under_root(path=artifact_abs, root=self._workspace_root)
                    else None
                ),
            )
            storage_layout = self._storage_layout()
            artifact_ref = storage_layout.model_reference_for_path(
                artifact_path=artifact_abs,
                workspace_root=self._workspace_root,
            )
            artifact_handle = storage_layout.register_artifact(artifact_abs)
            fs_read_path = None
            if artifact_ref.artifact_readable_via_fs and self._workspace_root is not None:
                fs_read_path = (
                    artifact_abs.resolve().relative_to(self._workspace_root.resolve()).as_posix()
                )
            content_for_message = self._build_transcript_stub(
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                step=step,
                content_json=content_json,
                original_chars=original_chars,
                preview_text=preview_text,
                preview_chars=preview_chars,
                offloaded=True,
                transcript_shaped=True,
                artifact_locator=artifact_ref.locator,
                artifact_handle=artifact_handle,
                artifact_saved=True,
                artifact_readable_via_fs=artifact_ref.artifact_readable_via_fs,
                artifact_location=artifact_ref.artifact_location,
                fs_read_path=fs_read_path,
                secrets_hidden=stored_json != content_json,
                continuation_metadata=continuation_metadata,
            )
            return OffloadResult(
                content_for_message=content_for_message,
                offloaded=True,
                transcript_shaped=True,
                artifact_locator=artifact_ref.locator,
                artifact_fs_path=str(artifact_abs),
                artifact_readable_via_fs=artifact_ref.artifact_readable_via_fs,
                artifact_location=artifact_ref.artifact_location,
                original_chars=original_chars,
                preview_chars=preview_chars,
                message_chars=len(content_for_message),
                error=None,
            )
        except Exception as exc:
            safe_error = str(redact_secrets(str(exc)))
            content_for_message = self._build_transcript_stub(
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                step=step,
                content_json=content_json,
                original_chars=original_chars,
                preview_text=preview_text,
                preview_chars=preview_chars,
                offloaded=False,
                transcript_shaped=True,
                error=safe_error,
                continuation_metadata=continuation_metadata,
            )
            return OffloadResult(
                content_for_message=content_for_message,
                offloaded=False,
                transcript_shaped=True,
                artifact_locator=None,
                artifact_fs_path=None,
                artifact_readable_via_fs=False,
                artifact_location=None,
                original_chars=original_chars,
                preview_chars=preview_chars,
                message_chars=len(content_for_message),
                error=safe_error,
            )
