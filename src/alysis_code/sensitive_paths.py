"""Shared path-only credential classification, independent of filesystem tools."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from fnmatch import fnmatchcase
from typing import Any

_SHOWN = 20

_SAFE_ENV_TEMPLATE_SUFFIXES = (
    ".example",
    ".sample",
    ".template",
    ".dist",
    ".defaults",
)


_PRIVATE_KEY_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".ppk", ".jks", ".keystore")


_PRIVATE_KEY_NAMES = {
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
}


_CREDENTIAL_FILE_NAMES = {
    ".git-credentials",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "application_default_credentials.json",
    "auth.json",
    "credentials",
    "credentials.json",
    "credentials.tfrc.json",
    "dockerconfigjson",
    "kubeconfig",
    "netrc",
    "saved_keys.json",
    "service-account.json",
    "service_account.json",
}


_SENSITIVE_DIRECTORY_NAMES = {
    ".aws",
    ".azure",
    ".docker",
    ".git",
    ".gnupg",
    ".kube",
    ".ssh",
    ".alysis",
}


def in_key_folder(path: str | os.PathLike[str]) -> bool:
    """Whether a path is a folder that holds keys and sign-ins, or lies in one."""

    return sensitive_path_category(path) == "credential_directory"


def sensitive_path_category(path: str | os.PathLike[str]) -> str | None:
    """Classify credential-bearing paths without opening or inspecting their content."""

    normalized = os.fspath(path).replace("\\", "/").strip("/")
    parts = [part.casefold() for part in normalized.split("/") if part]
    if not parts:
        return None
    name = parts[-1]

    if any(part in _SENSITIVE_DIRECTORY_NAMES for part in parts):
        return "credential_directory"

    if name == ".env" or name.startswith(".env."):
        if name.endswith(_SAFE_ENV_TEMPLATE_SUFFIXES):
            return None
        return "environment_file"

    if name in _PRIVATE_KEY_NAMES or (
        name.endswith(_PRIVATE_KEY_SUFFIXES) and not name.endswith(".pub")
    ):
        return "private_key"

    if name in _CREDENTIAL_FILE_NAMES:
        return "credential_file"
    if name.startswith(("service-account-", "service_account_")) and name.endswith(".json"):
        return "credential_file"
    if name.startswith(("secret.", "secrets.")) or name in {
        "secret",
        "secrets",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
    }:
        return "secret_file"
    if len(parts) >= 2 and parts[-2:] == [".aws", "credentials"]:
        return "credential_file"
    if len(parts) >= 2 and parts[-2:] == [".docker", "config.json"]:
        return "credential_file"
    if len(parts) >= 2 and parts[-2:] == [".azure", "accesstokens.json"]:
        return "credential_file"
    return None


def git_names_secret_file(word: str) -> bool:
    """Whether a word of a Git command names a file that may hold secrets, in any of Git's ways.

    The question before a command and the reader that answers it both ask here, so nothing is
    shown that the question didn't see. Quotes don't count: a shell may leave them in the word.
    """

    word = word.replace("'", "").replace('"', "")
    if word.startswith("--"):
        return False
    names = [] if word.startswith("-") else [word]
    for colon in re.finditer(":", word):
        # A file of a commit or of the index (``HEAD:a/b``, ``:0:b``), lines of one
        # (``-L1,5:b``), or a path with a sign for how to read it (``:/b``, ``:(icase)b``).
        name = word[colon.end() :]
        if sign := re.match(r"\(([^)]*)\)", name):
            if "exclude" in sign[1]:
                continue
            name = name[sign.end() :]
        if not name[:1].isspace():
            names.append(name)
    # Git fills in a wildcard itself where a shell leaves it as it is.
    return any(
        sensitive_path_category(name) or wildcard_can_name_sensitive_path(name, by_shell=False)
        for name in names
    )


def secret_files_note(names: Iterable[str] | None, *, instead: str) -> dict[str, Any]:
    """What a tool that reads many files says about those it left out for their name.

    The names must come from the scope alone. Those of matching files would tell what is in them.
    ``None`` says that there was no time to look for the names.
    """

    note = f"Files that may hold passwords or keys are left out, whatever is in them. {instead}"
    if names is None:
        return {"secret_files_left_out": {"note": f"{note} There was no time to list them."}}
    shown = sorted({_key_folder_of(name) or name for name in names})
    if not shown:
        return {}
    return {
        "secret_files_left_out": {
            "files": sorted(shown, key=lambda name: name.count("/"))[:_SHOWN],
            "count": len(shown),
            "note": note,
        }
    }


def _key_folder_of(path: str) -> str | None:
    parts = path.split("/")
    for index, part in enumerate(parts[:-1], start=1):
        if in_key_folder(part):
            return "/".join(parts[:index]) + "/"
    return None


_WILDCARD_SIGNS = "*?["
# No path is longer than this. A longer word is not searched: it counts if a shell fills it in.
_MAX_PATTERN_LENGTH = 4096
_MAX_PATTERN_PART_LENGTH = 255
_SECRET_FILE_NAMES = (
    frozenset({".env", "secret", "secrets", "secrets.json", "secrets.yaml", "secrets.yml"})
    | _PRIVATE_KEY_NAMES
    | _CREDENTIAL_FILE_NAMES
)
_SECRET_NAME_STARTS = (".env.", "secret.", "secrets.", "service-account-", "service_account_")


def wildcard_can_name_sensitive_path(
    path: str | os.PathLike[str], *, by_shell: bool = True
) -> bool:
    """Whether a path with wildcards is aimed at a name that holds keys or sign-ins.

    ``src/s*`` also matches ``secrets``, and ``*`` matches everything: they are aimed at no file
    in particular, like the name of the folder itself. So a wildcard counts if it spells at least
    two thirds of such a name, as ``.en?`` and ``id_r*`` do. A shell's ``*`` leaves hidden names
    out, so after a dot every match of a wildcard that the shell fills in (``by_shell``) counts.
    """

    text = os.fspath(path).replace("\\", "/")
    if not any(sign in text for sign in _WILDCARD_SIGNS):
        return False
    if len(text) > _MAX_PATTERN_LENGTH:
        return by_shell
    parts = [part.casefold() for part in text.split("/") if part]
    for index, part in enumerate(parts):
        if not any(sign in part for sign in _WILDCARD_SIGNS):
            continue
        if part.strip("*") == ".git" and {".", "*", "**"}.issuperset(parts[:-1]) and text[0] != "/":
            continue  # a project's own ``.gitignore`` and ``.github``, often left out of a copy
        if len(part) > _MAX_PATTERN_PART_LENGTH:
            if by_shell:
                return True
        elif _is_aimed_at_a_secret(part, last=index == len(parts) - 1, by_shell=by_shell):
            return True
    return False


def _is_aimed_at_a_secret(part: str, *, last: bool, by_shell: bool) -> bool:
    names = _SENSITIVE_DIRECTORY_NAMES | _SECRET_FILE_NAMES if last else _SENSITIVE_DIRECTORY_NAMES
    signs = _pattern_signs(part)
    if by_shell and part.startswith("."):
        if any(name.startswith(".") and fnmatchcase(name, signs) for name in names):
            return True
    if any(_spells(signs, name) for name in names):
        return True
    return last and (
        any(_spells(signs[:n], start) for start in _SECRET_NAME_STARTS for n in _may_spell(start))
        or any(_spells(signs[-n:], end) for end in _PRIVATE_KEY_SUFFIXES for n in _may_spell(end))
    )


def _pattern_signs(pattern: str) -> str:
    """``.[e]n**`` as ``.?n*``: one sign for each. Shells differ in what they take a set for."""

    pattern = re.sub(r"\[([:=.])(?:[^]]+|\])\1\]", "?", pattern)  # ``[:alpha:]``, inside a set
    pattern = re.sub(r"(?s)\[[!^]?.[^]]*\]", "?", pattern)  # ``[ab]``, ``[!]a]``
    return re.sub(r"\*+", "*", pattern)


def _may_spell(name: str) -> range:
    """How many signs can spell ``name``: no more than its own, with a ``*`` around each."""

    return range(1, 2 * len(name) + 2)


def _spells(signs: str, name: str) -> bool:
    """Whether the pattern matches ``name`` and ``*`` supplies at most a third of it."""

    spelled = len(signs) - signs.count("*")
    if spelled > len(name) or 3 * spelled < 2 * len(name) or signs[0] not in ("*", "?", name[0]):
        return False
    return fnmatchcase(name, signs)
