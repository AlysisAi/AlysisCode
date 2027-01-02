"""Fixed file-tool dispatcher, launched only inside the OS sandbox by the host.

No configuration, credentials, model calls or arbitrary module/function dispatch.
The OS policy, rather than a directory snapshot, governs concurrent path changes.
"""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import os
import stat
import sys
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from typing import Any

from .project_folders import allowed_roots, containing_root, folder_scope, validate_worker_folders

# Each worker handles one request. Load only its implementation so a file
# listing does not pay for importing Git and test discovery at every launch.
READS_GIT_ITSELF = os.name == "nt"
_GIT_READER = ".tools.git_readonly" if READS_GIT_ITSELF else ".tools.git"
_READ_MODULES = {
    "fs_read": ".tools.fs",
    "fs_list": ".tools.fs",
    "search_rg": ".tools.search",
    "symbol_search": ".tools.symbols",
    "repo_map": ".tools.repo_map",
    "test_discover": ".tools.test_discovery",
    "git_diff": _GIT_READER,
    "git_history": _GIT_READER,
    "git_status": _GIT_READER,
    "git_shell_inspect": ".git_shell_inspection",
}
READ_TOOLS = frozenset((*_READ_MODULES, "mutation_snapshot"))
# These read the folder as a Git repository.
REPOSITORY_TOOLS = frozenset({"git_diff", "git_history", "git_status", "git_shell_inspect"})
# These fixed operations use only the interpreter. Listing may consult Git for ignore rules.
FILESYSTEM_ONLY_TOOLS = frozenset(
    {
        "fs_read",
        "mutation_snapshot",
        "fs_write_prepared",
        "fs_edit_prepared",
        "fs_move",
        "fs_copy",
        "fs_delete",
        "fs_mkdir",
        "fs_settle",
    }
)


def mutation_snapshot(*, root: Path) -> dict[str, Any]:
    """Observe metadata without executing Git or deliberately traversing links.

    The worker's native policy still governs concurrent directory replacements.
    """
    from .runtime_artifacts import is_runtime_artifact_path
    from .sandbox_bookkeeping import command_file_signature

    signatures = {}
    pending = [root]
    visited = 0
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                visited += 1
                if visited > 20_000:
                    raise ValueError("Mutation snapshot exceeded its entry limit")
                relative = Path(entry.path).relative_to(root).as_posix()
                if is_runtime_artifact_path(relative, root=root):
                    continue
                metadata = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(metadata.st_mode):
                    pending.append(Path(entry.path))
                else:
                    signatures[relative] = command_file_signature(metadata)
    return {"signatures": signatures}


MAX_REQUEST_BYTES = 12_000
MAX_RESULT_BYTES = 2 * 1024 * 1024
WRITE_TOOLS = frozenset(
    {
        "git_apply_patch",
        "fs_write_prepared",
        "fs_edit_prepared",
        "fs_move",
        "fs_copy",
        "fs_delete",
        "fs_mkdir",
        "image_create_bytes",
        "fs_settle",
    }
)


def execute_write(name: str, arguments: dict[str, Any], root: Path) -> dict[str, Any]:
    from .tools.fs import (
        FilePrecondition,
        PreparedFsEdit,
        PreparedFsWrite,
        assert_file_precondition,
        fs_copy,
        fs_delete,
        fs_mkdir,
        fs_move,
        write_prepared_fs_edit,
        write_prepared_fs_write,
    )

    if name not in WRITE_TOOLS or not isinstance(arguments, dict):
        raise ValueError("Invalid contained mutation request")
    args = dict(arguments)
    if any(key in args for key in ("root", "root_obj", "path_obj")):
        raise ValueError("Mutation root belongs to the launcher")
    if name == "image_create_bytes":
        from .tools.image_generation import _atomic_create_bytes

        target = (root / args["path"]).resolve()
        containing_root(root, target)
        _atomic_create_bytes(target, base64.b64decode(args["payload"], validate=True))
        return {"created": True}
    if name == "fs_settle":
        from .interrupted_writes import settle

        return settle(root=root, **args)
    for key in ("precondition", "source_precondition", "destination_precondition"):
        if key in args:
            args[key] = FilePrecondition(**args[key])
    if name in {"fs_write_prepared", "fs_edit_prepared"}:
        path = str(args["path"])
        target = (root / path).resolve()
        containing_root(root, target)
        in_place = args.pop("in_place", False) is True
        if name == "fs_write_prepared":
            prepared = PreparedFsWrite(root_obj=root, path_obj=target, **args)
            return write_prepared_fs_write(prepared, root=root, in_place=in_place)
        prepared = PreparedFsEdit(root_obj=root, path_obj=target, **args)
        return write_prepared_fs_edit(prepared, root=root, in_place=in_place)
    if name == "git_apply_patch":
        from .tools.git import git_apply_patch

        for item in args.pop("preconditions", []):
            assert_file_precondition(root=root, precondition=FilePrecondition(**item))
        return git_apply_patch(root=root, isolated_object_store=True, **args)
    function = {
        "fs_move": fs_move,
        "fs_copy": fs_copy,
        "fs_delete": fs_delete,
        "fs_mkdir": fs_mkdir,
    }[name]
    return function(root=root, **args)


def execute(name: str, arguments: dict[str, Any], root: Path) -> dict[str, Any]:
    if name not in READ_TOOLS or not isinstance(arguments, dict) or "root" in arguments:
        raise ValueError("Invalid contained read request")
    if name == "mutation_snapshot":
        function = mutation_snapshot
    else:
        function = getattr(import_module(_READ_MODULES[name], __package__), name)
    # path_base is already resolved by main's tool wrapper. Never forward unknown
    # keywords or a caller-supplied host root into a reader.
    accepted = set(inspect.signature(function).parameters) - {"root"}
    supplied = {key: value for key, value in arguments.items() if key != "path_base"}
    if unknown := sorted(map(str, set(supplied) - accepted)):
        # The last three are the engine's own.
        offered = sorted(accepted - {"without_links", "without_keys", "without_secrets"})
        raise ValueError(
            f"Unsupported argument: {', '.join(unknown)}. {name} accepts: {', '.join(offered)}"
        )
    return function(root=root, **supplied)


def inspect_with_opaque_files(request: dict[str, Any], root: Path) -> dict[str, Any]:
    """Apply extra denials inside the fixed worker, including on opened handles."""
    from .host_file_handles import host_file_action, windows_workspace_paths
    from .host_file_policy import HostFilePolicy
    from .macos_access import FileIdentity

    values = request["opaque_files"]
    if request["tool"] != "fs_read" or not isinstance(values, list) or not 0 < len(values) <= 16:
        raise ValueError("Invalid opaque file inspection")
    identities = tuple(FileIdentity(**value) for value in values)
    for identity in identities:
        identity.check()
    policy = HostFilePolicy.capture()
    policy = replace(
        policy, private_roots=(*policy.private_roots, *(Path(i.path) for i in identities))
    )
    with windows_workspace_paths(root, additional=allowed_roots(root)[1:]):
        with host_file_action(policy, readonly=True):
            result = execute(request["tool"], request["arguments"], root)
    # A renamed/replaced authentication input must not return bytes under an
    # unrelated spelling. Check before the result can leave the contained worker.
    for identity in identities:
        identity.check()
    return result


def main() -> int:
    try:
        if os.name == "nt" and "ALYSIS_MXC_FILE_WORKER_LOCALAPPDATA" in os.environ:
            # AppContainer rewrites TEMP/TMP at process creation. Restore
            # the launcher's locations before starting file tools or children.
            os.environ["TEMP"] = os.environ["TMP"] = os.environ["TMPDIR"]
            scratch_local = os.environ.pop("ALYSIS_MXC_FILE_WORKER_LOCALAPPDATA")
            if scratch_local:
                os.environ["LOCALAPPDATA"] = scratch_local
        if sys.platform == "linux":
            from .file_worker_confinement import confine_file_worker

            confine_file_worker()
        if len(sys.argv) == 4 and sys.argv[1] == "--request-file":
            # The expected digest travels in the launch command, not in the
            # workspace packet. A racing writer cannot change the approved input.
            from .host_file_handles import open_windows_packet_read

            packet = Path(sys.argv[2])
            opener = open_windows_packet_read(packet) if os.name == "nt" else packet.open("rb")
            with opener as stream:
                raw = stream.read(32 * 1024 * 1024 + 1)
            if len(raw) > 32 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != sys.argv[3]:
                raise ValueError("Contained request packet changed")
        elif len(sys.argv) != 2 or len(sys.argv[1]) > 4 * MAX_REQUEST_BYTES // 3 + 4:
            raise ValueError("Contained read request is too large")
        else:
            raw = base64.b64decode(sys.argv[1], validate=True)
            if len(raw) > MAX_REQUEST_BYTES:
                raise ValueError("Contained read request is too large")
        request = json.loads(raw)
        if (
            not isinstance(request, dict)
            or not {"tool", "arguments"}.issubset(request)
            or set(request)
            - {"tool", "arguments", "project_folders", "opaque_files", "git_settings"}
            or ("git_settings" in request and request["tool"] not in REPOSITORY_TOOLS)
        ):
            raise ValueError("Invalid contained read envelope")
        receipts = []
        root = Path.cwd()
        # The launcher supplies these roots independently of model arguments;
        # the OS sandbox grants the same folders for this invocation.
        with folder_scope(root, validate_worker_folders(request.get("project_folders"))):
            if "opaque_files" in request:
                result = inspect_with_opaque_files(request, root)
            elif request["tool"] in WRITE_TOOLS:
                from contextlib import nullcontext

                from . import committed_edits
                from .host_file_handles import windows_workspace_paths
                from .interrupted_writes import operation_of_packet
                from .tools.fs import file_operation

                operation = (
                    operation_of_packet(Path(sys.argv[2]).name) if len(sys.argv) == 4 else None
                )
                observe = (
                    committed_edits.observe(root, receipts.append)
                    if request["tool"] in committed_edits.TRACKED_WORKER_TOOLS
                    else nullcontext()
                )
                with (
                    observe,
                    file_operation(operation),
                    windows_workspace_paths(root, additional=allowed_roots(root)[1:]),
                ):
                    result = execute_write(request["tool"], request["arguments"], root)
            elif "git_settings" in request:
                from .tools.git_readonly import given_settings

                with given_settings(request["git_settings"]):
                    result = execute(request["tool"], request["arguments"], root)
            else:
                result = execute(request["tool"], request["arguments"], root)
        envelope = {"ok": True, "result": result}
        if len(receipts) == 1:
            envelope["committed_edit"] = receipts[0]
        encoded = json.dumps(envelope, ensure_ascii=True)
        if len(encoded) > MAX_RESULT_BYTES and "committed_edit" in envelope:
            del envelope["committed_edit"]
            encoded = json.dumps(envelope, ensure_ascii=True)
        if len(encoded) > MAX_RESULT_BYTES:
            raise ValueError("Contained read result is too large; narrow the request")
        print(encoded)
        return 0
    except Exception as exc:
        from .tools.errors import GitDirectoryAccessError
        from .tools.fs import StaleFileError

        print(
            json.dumps(
                {
                    "ok": False,
                    "error": str(exc)[:2000],
                    "error_code": "git_directory_access_denied"
                    if isinstance(exc, GitDirectoryAccessError)
                    else None,
                    "stale_path": exc.path if isinstance(exc, StaleFileError) else None,
                },
                ensure_ascii=True,
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
