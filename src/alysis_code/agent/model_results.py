"""What the model reads of a tool's result: no echo of its own arguments, nothing only the host uses.

Each result stays in the chat and is sent again with every further step. The log and the host keep
the full one.
"""

from __future__ import annotations

from typing import Any

from .verification_result import shell_result_for_model, verification_result_for_model

_MAX_NAMED_FOLDERS = 100


def result_for_model(tool_name: str, result: Any, arguments: dict[str, Any]) -> Any:
    if not isinstance(result, dict):
        return result
    if tool_name == "verify_run":
        return verification_result_for_model(result)
    if tool_name == "shell_run":
        return shell_result_for_model(result, arguments.get("cmd"))
    if tool_name == "fs_list":
        return listing_for_model(result)
    if tool_name == "search_rg":
        return search_for_model(result)
    if tool_name in {"fs_read", "fs_read_lines"}:
        return reading_for_model(result)
    return result


def listing_for_model(result: dict[str, Any]) -> dict[str, Any]:
    """The files, and by name what exists here and isn't shown."""
    scope = result.get("scope")
    if not isinstance(scope, dict):
        return result
    notes: dict[str, Any] = {}
    if folders := scope.get("folders_not_opened"):
        notes["folders_not_opened"] = {
            "folders": folders[:_MAX_NAMED_FOLDERS],
            "count": len(folders),
            "note": (
                "These are here too, and their files are not below: programs often build into "
                "folders of this name. List one with it as root_path."
            ),
        }
    gitignore = scope.get("gitignore")
    if isinstance(gitignore, dict):
        if ignored := gitignore.get("ignored_files"):
            notes["files_ignored_by_git"] = ignored
        if limitation := gitignore.get("limitation"):
            notes["gitignore_limitation"] = limitation
    left_out = {"scope", "entries"}
    if result.get("truncated") is False:
        left_out |= {"max_results", "returned_count"}
    shown = {key: value for key, value in result.items() if key not in left_out}
    # The files come last: of a long list the model may first see only the beginning.
    return {**shown, **notes, "entries": result.get("entries")}


def search_for_model(result: dict[str, Any]) -> dict[str, Any]:
    """The matches. How it was searched is said again only when nothing was found."""
    if "matches" not in result:
        return result
    left_out = {"backend", "before_context", "after_context"}
    if result["matches"]:
        left_out |= {"pattern", "literal", "case_sensitive", "include_hidden"}
    if result.get("truncated") is False:
        left_out.add("returned_matches")
    left_out |= {
        key
        for key in ("per_file_truncated", "match_text_truncated", "context_text_truncated")
        if result.get(key) is False
    }
    return {key: value for key, value in result.items() if key not in left_out}


def reading_for_model(result: dict[str, Any]) -> dict[str, Any]:
    left_out = {"read_ledger_forced", "read_receipt_id"}
    if result.get("truncated") is False:
        left_out |= {"bytes_read", "max_bytes"}
    return {key: value for key, value in result.items() if key not in left_out}
