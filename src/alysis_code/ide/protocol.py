from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any, TypeAlias

from ..atomic_io import is_disk_full, is_disk_read_only
from ..command_redaction import (
    CHANGED_LINES,
    COMMAND_APPROVAL_KINDS,
    COMMAND_FIELDS,
    CommandShell,
    HiddenCommand,
    SecretPattern,
    hide_in_command,
)
from ..github_tokens import GITHUB_TOKEN
from ..program_secrets import (
    hide_after_names,
    hide_quoted_settings,
    hide_settings_in_texts,
    is_open_text,
    is_plain_default,
)
from ..unicode_text import well_formed_json

PROTOCOL_VERSION = "1"
EXPLICIT_SKILL_INVOCATION = {"version": 1, "field": "skill", "scope": "turn"}
MAX_REQUEST_BYTES = 1024 * 1024

JsonPrimitive: TypeAlias = str | int | float | bool | None
JsonValue: TypeAlias = JsonPrimitive | list["JsonValue"] | dict[str, "JsonValue"]
RequestId: TypeAlias = str | int | None

REDACTED_VALUE = "<redacted>"
REDACTED_PRIVATE_KEY = "<redacted-private-key>"

# Tokenizers and secretaries keep no secrets.
# "/etc/passwd: Permission denied" names a file.
_SECRET_WORDS = (
    r"api[_-]?key|token(?!i[sz][aei])|secret(?!ar)|password|credential"
    r"|passphrase|passcode|(?<!/)passwd"
)
_SECRET_KEY_PATTERN = re.compile(rf"({_SECRET_WORDS}|authorization)", re.I)
_SECRET_VALUE_MIN_LENGTH = 6
# In a text written inside another one, "\\n" stands before a key that begins a line.
_KEY_START = r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))"
# A name or a token is read from its first character only. Trying again at every hyphen and dot in
# it finds nothing more and takes minutes for a long run without spaces, such as encoded data.
_GENERIC_SECRET_PATTERNS = (
    re.compile(rf"{_KEY_START}sk-[A-Za-z0-9_-]{{12,}}\b"),
    # GitHub's tokens come before what is only signed: some of them end in a signed part.
    re.compile(rf"{_KEY_START}{GITHUB_TOKEN}"),
    re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\b"),
    # The names of Amazon's access keys.
    re.compile(rf"{_KEY_START}(?:AKIA|ASIA)[0-9A-Z]{{16}}(?![A-Za-z0-9_])"),
)
# A name is read once, from the start of its run of name signs to its last secret word and on to the
# end of the run. Trying every place of a long run again took time that grew with the square of its
# length.
SECRET_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)(?<![A-Z0-9_.-])((?>[A-Z0-9_.-]*(?:api[_-]?key|token|secret|password|credential)"
    r"[A-Z0-9_.-]*)\s*[:=]\s*)([^\s,;&]+)"
)
# "pwd" is short for a password and for the folder one is in: the value tells which. In a text
# inside another one, backslashes also stand before a quote and in "\\u00e9".
_FOLDER = (
    r"(?:\\*[\"'`])?(?:(?:~|\.\.?)(?=[/\\\s\"'`,;]|\Z)|/|[A-Z]:[/\\]|\$\(|%cd%"
    r"|\\{2,}(?![\\\"']|u[0-9a-f]{4}))"
)
_SECRET_NAME = (
    rf"(?=[A-Z0-9_.-]*?(?:{_SECRET_WORDS}|pwd(?![A-Z0-9_.-])"
    rf"(?!\\*[\"'*`]*\s*[:=]+\s*{_FOLDER})))[A-Z0-9_.-]++"
)
# A model writes the name in bold or as code ("**Password:** …", "`token`: …"): the marks around it
# belong to the name, or they would be hidden in place of the value behind them.
_NAME_AND_SIGN = (
    rf"(?i)(?<![A-Z0-9_.-])({_SECRET_NAME}[*`]{{0,3}}\s*(?:=>|={{1,3}}|:=?)(?:[*_`]{{1,3}}[^\S\n]+|"
)
_ASSIGNED_VALUE = r"((?:\"[^\"\n]*\"|'[^'\n]*')[^\s,;&]*|[^\s,;&]+)"
_SECRET_ASSIGNMENT_PATTERN = re.compile(rf"{_NAME_AND_SIGN}\s*)){_ASSIGNED_VALUE}")
# Where a type stands between the name and the text: 'password: str = "…"', 'let key: &str = "…"'.
# No type is read further than one can be long: a line without spaces, such as a program made small,
# would be read to its end once for each name in it.
_TYPED_ASSIGNMENT_PATTERN = re.compile(
    rf"(?i)(?<![A-Z0-9_.-])({_SECRET_NAME}\s*:[^\S\n]*[^\s=,;|]{{1,100}}+"
    r"(?:[^\S\n]*\|[^\S\n]*[^\s=,;|]{1,100}+){0,8}[^\S\n]+=[^\S\n]*)"
    r"([A-Z]{0,2}(?:\"[^\"\n]*\"|'[^'\n]*'|`[^`\n]*`))"
)
# As settings files have it: '{"password": "…"}', also as a text inside another one, where each
# quote has a backslash. The quotes stay, or the file could no longer be read as one.
# Between quotes the name can be in any script.
_QUOTED_SECRET_NAME = _SECRET_NAME.replace("[A-Z0-9_.-]", r"[^\s\"'\\:,;{}()?!]")
_QUOTED_NAME_AND_SIGN = (
    rf"(?i)((?<!\\)(?P<mark>\\*+[\"']){_QUOTED_SECRET_NAME}(?P=mark)\s*(?:=>|={{1,3}}|:=?)"
)
_QUOTED_NAME_PATTERN = re.compile(
    rf"{_QUOTED_NAME_AND_SIGN}\s*)"
    r"(?:(?P<open>\\*+[\"'])(?P<text>(?:\\{3}[\"']|(?!(?P=open))(?:\\.|[^\n]))++)"
    r"|(?P<bare>[^\s,;&}\[{\"'\\][^\s,;&}]*))"
)
# What is taken where the first value is missing: 'password = env.DB_PASSWORD || "…"'.
_FALLBACK_PATTERN = re.compile(
    rf"(?i)((?<![A-Z0-9_.-]){_SECRET_NAME}(?:[^\S\n]{{0,8}}:[^\n=;]{{0,80}})?"
    r"[^\S\n]{0,8}:?=(?![=>])[^\n;]{0,200}?"
    r"(?:[^\S\n](?:or|else|:)[^\S\n]{1,8}|(?:\|\||\?\?)[^\S\n]{0,8}))"
    r"(?P<open>[\"'`])[^\"'`\n]+(?P=open)"
)
# 'password = os.getenv("DB_PASSWORD", "…")', once the call is hidden up to its comma.
_CALL_DEFAULT_PATTERN = re.compile(
    rf"({re.escape(REDACTED_VALUE)},[^\S\n]{{0,8}})(?P<open>[\"'`])[^\"'`\n]+(?P=open)(?=\s{{0,8}}\))"
)
# Program code says where a secret comes from, not what it is: "token = self.read_token()",
# "password = os.environ["DB_PASSWORD"]", "token: str", "max_tokens = 4096". Only what can't be a
# secret itself counts. A text or a long number inside a call still hides the whole value.
_CODE_NAME = r"[^\W\d]\w*(?:\.[^\W\d]\w*)*+"
_SETTING_NAME = r"[A-Z]+(?:_[A-Z]+)+"
_CODE_ARGUMENTS = (
    rf"(?:[^\W\d]\w*|(?<!\w)\d{{1,3}}(?!\w)|\"{_SETTING_NAME}\"|'{_SETTING_NAME}'|[ \t.,=])*+"
)
# Whatever is glued behind it, also behind a closing sign, makes it a text of its own: "None)x7".
_CODE_END = r"(?=(?:[:)\]}`]++[.!?]?)?(?:[\s,;]|\Z))"
_CODE_CALL = rf"{_CODE_NAME}(?:\({_CODE_ARGUMENTS}\)|\[{_CODE_ARGUMENTS}\])"
_DOTTED_CALL_PATTERN = re.compile(rf"(?=\w+\.){_CODE_CALL}{_CODE_END}")
_CODE_WORD_PATTERN = re.compile(
    rf"(?:\$\{{\w+\}}|\${_SETTING_NAME}|\"\"|''"
    rf"|None|null|nil|undefined|true|false|True|False|str|string|bytes|bool|boolean){_CODE_END}"
)
# "password: Winter(Berlin)" could be somebody's password, " = " with spaces is an assignment.
_ASSIGNED_CALL_PATTERN = re.compile(rf"{_CODE_CALL}{_CODE_END}")
_COMPARED_NAME_PATTERN = re.compile(rf"[^\W\d]+(?:\.[^\W\d]+)*+{_CODE_END}")
_COMPARED_NUMBER_PATTERN = re.compile(rf"\d+(?:\.\d+)+{_CODE_END}")
# Machines make tokens, people choose passwords, and those can look like code: "my.Password(1)".
# Behind such a name a call counts only with spaces around the sign and nothing in its brackets
# but the name of a setting.
_CHOSEN_NAME_PATTERN = re.compile(r"(?i)pass(?:word|wd|phrase|code)|pwd|credential|secret")
_PLAIN_CALL_PATTERN = re.compile(
    rf"{_CODE_NAME}(?:\((?:\"{_SETTING_NAME}\"|'{_SETTING_NAME}')?\)"
    rf"|\[(?:\"{_SETTING_NAME}\"|'{_SETTING_NAME}')\]){_CODE_END}"
)
# "20.12.1984" and "20.12.84" are days, and people take those as passwords.
_VERSION_PATTERN = re.compile(
    rf"(?!\d\d?\.\d\d?\.\d\d{_CODE_END})\d{{1,3}}(?:\.\d{{1,3}}){{2,}}{_CODE_END}"
)
_TOKEN_COUNT_PATTERN = re.compile(rf"\d{{1,7}}{_CODE_END}")
# In a patch the text is known to be code, and more can be told apart there. A number about tokens
# is a count ("max_output_tokens": 384_000) or a price ("input_cost_per_token": 0.00000044); a price
# has a decimal point or an exponent, so a code of digits alone stays hidden. A value can also be a
# type ("cancellation_token: Any") or another name for the same thing ("p_token: claim.token").
_WRITTEN_TOKEN_COUNT_PATTERN = re.compile(rf"\d{{1,3}}(?:_\d{{3}}){{1,3}}{_CODE_END}")
_TOKEN_PRICE_NAME_PATTERN = re.compile(r"(?i)(?:cost|price|rate)[A-Z0-9_.-]*tokens?\Z")
_TOKEN_PRICE_PATTERN = re.compile(
    rf"(?i)\d{{1,3}}(?:\.[\d_]{{1,15}}(?:e[+-]?\d{{1,2}})?|e[+-]?\d{{1,2}}){_CODE_END}"
)
_CODE_TYPE_PATTERN = re.compile(
    rf"(?:Any|any|unknown|object|String|int|integer|number|float|void|char){_CODE_END}"
)
_SECRET_NAMED_AGAIN_PATTERN = re.compile(
    rf"(?i)(?:[^\W\d]+\.)*+(?=[^\W\d]*(?:token|api_?key)s?{_CODE_END})[^\W\d]++"
)
# A workflow file takes the secret from elsewhere: "api_key: ${{ secrets.API_KEY }}".
_FILLED_IN_WORKFLOW_PATTERN = re.compile(rf"\$\{{\{{[^{{}}\"'`\n]{{1,200}}\}}\}}{_CODE_END}")
_OR_ELSE = r"(?:[^\S\n]{1,8}or[^\S\n]{1,8}|[^\S\n]{0,8}(?:\|\||\?\?)[^\S\n]{0,8})"
# In code and in patches a value can stand on the next line, where a patch has its own sign first.
# But not when that line begins with a name of its own: then the value is missing.
_NEXT_LINE = (
    r"[^\S\n]*(?:\r?\n[-+ ]?+[^\S\n]*+"
    r"(?!\r?\n|[-\w.$\"']{1,80}[^\S\n]*(?::(?!:)|=(?!=))))?"
)
_ASSIGNMENT_IN_CODE_PATTERN = re.compile(
    rf"{_NAME_AND_SIGN}{_NEXT_LINE}))(\$\{{\{{[^{{}}\n]{{1,200}}\}}\}}|{_ASSIGNED_VALUE[1:]}"
)
# 'get("SECRET_KEY", "…")', 'env.API_KEY || "…"': the secret is what a look-up gives when it finds
# nothing, whatever the result is called.
_LOOK_UP_DEFAULT_PATTERN = re.compile(
    rf"(?i)(\w\({_NEXT_LINE}(?P<mark>[\"'`]){_QUOTED_SECRET_NAME}(?P=mark)"
    rf"[^\S\n]{{0,8}},{_NEXT_LINE}(?:[A-Z_]{{1,30}}[^\S\n]?=[^\S\n]?)?"
    rf"|(?P<key>[\"'`]){_QUOTED_SECRET_NAME}(?P=key)[)\]]{{1,2}}{_OR_ELSE}"
    rf"|(?<![A-Z0-9_.-]){_SECRET_NAME}[)\]]{{0,2}}{_OR_ELSE})"
    r"(?P<open>[\"'`])(?P<text>[^\"'`\s\\]{6,})(?P=open)"
)
# The name and the sign alone, for program code: what belongs to the value is read there as code.
_PROGRAM_PATTERNS = (
    re.compile(rf"{_NAME_AND_SIGN}{_NEXT_LINE}))(?=[^\s,;&])"),
    _TYPED_ASSIGNMENT_PATTERN,
    re.compile(rf"{_QUOTED_NAME_AND_SIGN}{_NEXT_LINE})(?=[^\s,;&])"),
    _FALLBACK_PATTERN,
)
# A line of settings in a text of a program: "password = sunshine".
_SETTING_LINE_PATTERN = re.compile(
    rf"(?im)^[-+ ]?[^\S\n]*(?:export[^\S\n]+)?{_NAME_AND_SIGN.removeprefix('(?i)')}[^\S\n]*))"
    rf"(?!{_CODE_WORD_PATTERN.pattern})(?P<word>[^\W\d_]+(?:-[^\W\d_]+)*)"
    r"(?=[^\S\n]*(?:$|\r|[\"'`]))"
)
# The same in a text about code: "`password: sunshine`" and "`Server=db;Password=sunshine`". With
# spaces around its sign, or in brackets, it is code.
_QUOTED_SETTING_PATTERN = re.compile(
    rf"(?i)(?<![^\s;`])({_SECRET_NAME}(?:=|:[^\S\n]*(?=[^\s;`]+`)))"
    rf"(?!{_CODE_WORD_PATTERN.pattern})(?P<word>[^\W\d_]+(?:-[^\W\d_]+)*)(?![^\s;`])"
)
# "Authorization: authHeader" and "Bearer authentication" name something, a key has digits.
_NAMED_IN_PROGRAM = r"(?![^\W\d]+(?:\.[^\W\d]+)*(?![\w~+/=-]))"
_AUTHORIZATION_SIGN = r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?"
_KEY_SIGNS = r"[A-Za-z0-9._~+/=-]{8,}"
_AUTHORIZATION_VALUE_PATTERN = re.compile(f"{_AUTHORIZATION_SIGN}{_KEY_SIGNS}")
_BEARER_TOKEN_PATTERN = re.compile(rf"(?i)\bbearer\s+{_KEY_SIGNS}")
_AUTHORIZATION_IN_PROGRAM_PATTERN = re.compile(
    f"{_AUTHORIZATION_SIGN}{_NAMED_IN_PROGRAM}{_KEY_SIGNS}"
)
_BEARER_IN_PROGRAM_PATTERN = re.compile(rf"(?i)\bbearer\s+{_NAMED_IN_PROGRAM}{_KEY_SIGNS}")
# A text in quotes that is a whole header value holds the key itself, also one without digits.
_AUTHORIZATION_TEXT_PATTERN = re.compile(
    rf"(?i)(?<=[\"'`])((?:authorization\s*[:=]\s*)(?:bearer\s+)?|bearer\s+)({_KEY_SIGNS})"
    r"(?=\\?[\"'`])"
)
# Whatever stands before the host of a web address, and for any other scheme (a database's, say) a
# name with a password: the plain name in ssh://git@host is no secret. No scheme is that long.
URL_USERINFO_PATTERN = re.compile(
    r"(?i)\b((?:git\+)?https?://|[a-z][a-z0-9+.-]{0,30}://(?=[^/@\s:]*:))"
    r"([^/@\s]+)@([A-Za-z0-9.-]+(?::\d+)?)"
)
_HIDDEN_URL_USERINFO_PATTERN = re.compile(
    URL_USERINFO_PATTERN.pattern.replace("([^/@", "((?!<redacted>)[^/@")
)
# "https://{user}:{password}@host" puts them in while the program runs.
_FILLED_IN_USERINFO_PATTERN = re.compile(r"(?:[$#%]?\{[^{}]*\}?|:)+")
_PRIVATE_KEY_BLOCK_PATTERNS = (
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"^PuTTY-User-Key-File-\d+:[^\r\n]*.*?^Private-MAC:[^\r\n]*",
        re.IGNORECASE | re.DOTALL | re.MULTILINE,
    ),
)
# The same secrets in a command, where the shell says what belongs to a value.
# Only where a value begins is asked of this one: read to its end, a long command with many names
# of secrets in one word would be read once for each of them.
_ASSIGNMENT_START_PATTERN = re.compile(
    SECRET_ASSIGNMENT_PATTERN.pattern.replace("([^\\s,;&]+)", "([^\\s,;&])")
)
_COMMAND_PATTERNS = (
    SecretPattern(
        re.compile(
            _AUTHORIZATION_VALUE_PATTERN.pattern.replace(
                "[A-Za-z0-9._~+/=-]{8,}", "([A-Za-z0-9._~+/=-]{8,})"
            )
        ),
        2,
    ),
    SecretPattern(re.compile(r"(?i)\bbearer\s+([A-Za-z0-9._~+/=-]{8,})"), 1),
    SecretPattern(_ASSIGNMENT_START_PATTERN, 2, open=True),
    SecretPattern(URL_USERINFO_PATTERN, 2, address=True),
    *(SecretPattern(pattern) for pattern in _GENERIC_SECRET_PATTERNS),
)


class ProtocolError(RuntimeError):
    def __init__(self, code: str, message: str, *, request_id: RequestId = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.request_id = request_id


@dataclass(frozen=True, slots=True)
class ProtocolRequest:
    id: RequestId
    method: str
    params: dict[str, Any]
    protocol_version: str = PROTOCOL_VERSION


def is_secret_name(name: str) -> bool:
    return _SECRET_KEY_PATTERN.search(name) is not None


def _env_secret_values() -> tuple[str, ...]:
    values: list[str] = []
    for key, value in os.environ.items():
        if not value or len(value) < _SECRET_VALUE_MIN_LENGTH:
            continue
        if _SECRET_KEY_PATTERN.search(key):
            values.append(value)
    return tuple(dict.fromkeys(values))


def _numbers_about_tokens(name: str) -> tuple[re.Pattern[str], ...]:
    """The counts and prices that can stand behind this name in a file of a project."""
    if _CHOSEN_NAME_PATTERN.search(name):
        return ()
    numbers: list[re.Pattern[str]] = []
    if name.lower().endswith("tokens"):
        numbers += (_TOKEN_COUNT_PATTERN, _WRITTEN_TOKEN_COUNT_PATTERN)
    if _TOKEN_PRICE_NAME_PATTERN.search(name):
        numbers.append(_TOKEN_PRICE_PATTERN)
    return tuple(numbers)


def _shown_in_code(name: str) -> tuple[re.Pattern[str], ...]:
    """What else can stand behind this name in program code without being a secret."""
    if _CHOSEN_NAME_PATTERN.search(name):
        return (_FILLED_IN_WORKFLOW_PATTERN,)
    return (
        _FILLED_IN_WORKFLOW_PATTERN,
        _CODE_TYPE_PATTERN,
        _SECRET_NAMED_AGAIN_PATTERN,
        *_numbers_about_tokens(name),
    )


def _hide_assigned_secret(match: re.Match[str], *, in_code: bool = False) -> str:
    if match[2].startswith(REDACTED_VALUE):
        # Hidden before. What stands behind it is no part of the value.
        return match[0]
    name_and_sign = match[1].rstrip()
    spaced = match[1].endswith("= ") and match[1][:-1].rstrip("=:").endswith(" ")
    shown = [_CODE_WORD_PATTERN]
    if _CHOSEN_NAME_PATTERN.search(name_and_sign):
        if name_and_sign.endswith("=="):
            shown.append(_VERSION_PATTERN)
        if spaced:
            shown.append(_PLAIN_CALL_PATTERN)
            if name_and_sign.endswith("=="):
                shown.append(_COMPARED_NAME_PATTERN)
    else:
        shown.append(_DOTTED_CALL_PATTERN)
        if name_and_sign.endswith(("==", "=>")):
            shown += (_COMPARED_NAME_PATTERN, _COMPARED_NUMBER_PATTERN)
        if spaced:
            shown.append(_ASSIGNED_CALL_PATTERN)
    name = name_and_sign.rstrip(":= \t*`")
    if name.lower().endswith("tokens"):
        shown.append(_TOKEN_COUNT_PATTERN)
    if in_code:
        shown += _shown_in_code(name)
        if (text := match[2][1:-1]) and match[2] in (f'"{text}"', f"'{text}'"):
            if is_open_text(text, name):
                return match[0]
    if any(pattern.match(match.string, match.start(2)) for pattern in shown):
        return match[0]
    return f"{match[1]}{REDACTED_VALUE}"


def _hide_quoted_secret(match: re.Match[str], *, in_code: bool = False) -> str:
    if match["open"]:
        if in_code and is_open_text(match["text"], match[1].strip("=:> \t\r\n\"'\\")):
            return match[0]
        return f"{match[1]}{match['open']}{REDACTED_VALUE}"
    # Without quotes of its own the value is a number, a word like null, or code.
    shown = [
        _CODE_WORD_PATTERN,
        _COMPARED_NAME_PATTERN,
        _DOTTED_CALL_PATTERN,
        _ASSIGNED_CALL_PATTERN,
    ]
    name = match[1].rstrip("=:> \t\r\n\"'\\")
    if name.lower().endswith("tokens"):
        shown.append(_TOKEN_COUNT_PATTERN)
    if in_code:
        shown += _shown_in_code(name)
    if any(pattern.match(match.string, match.start("bare")) for pattern in shown):
        return match[0]
    return f"{match[1]}{match['mark']}{REDACTED_VALUE}{match['mark']}"


def redact_private_keys(text: str, *, keep_lines: bool = False) -> str:
    """``keep_lines`` leaves the line ends of a hidden key, so that line numbers still fit."""
    for pattern in _PRIVATE_KEY_BLOCK_PATTERNS:
        text = pattern.sub(
            lambda key: REDACTED_PRIVATE_KEY + "\n" * (key[0].count("\n") if keep_lines else 0),
            text,
        )
    return text


def secret_text_redactor(
    *,
    extra_secrets: tuple[str, ...] = (),
    in_code: bool = False,
    in_program: bool = False,
    in_markdown: bool = False,
) -> Callable[[str], str]:
    """Hide secrets in many texts of one payload. The environment is read here, once: reading it
    for each text costs more than most answers. ``in_code`` is for files of a project and patches
    of them, ``in_program`` for those in a programming language, where a value without quotes is
    an expression and no text. ``in_markdown`` is for a text about code, with the code between
    backticks."""
    hide_assigned = partial(_hide_assigned_secret, in_code=in_code)
    hide_quoted = partial(_hide_quoted_secret, in_code=in_code)
    assignment = _ASSIGNMENT_IN_CODE_PATTERN if in_code else _SECRET_ASSIGNMENT_PATTERN
    authorization = (
        _AUTHORIZATION_IN_PROGRAM_PATTERN if in_program else _AUTHORIZATION_VALUE_PATTERN
    )
    bearer = _BEARER_IN_PROGRAM_PATTERN if in_program else _BEARER_TOKEN_PATTERN
    secrets = tuple(secret for secret in (*_env_secret_values(), *extra_secrets) if secret)

    def hide_userinfo(address: re.Match[str]) -> str:
        if in_program and _FILLED_IN_USERINFO_PATTERN.fullmatch(address[2]):
            return address[0]
        return f"{address[1]}{REDACTED_VALUE}@{address[3]}"

    def hide_default(look_up: re.Match[str]) -> str:
        if is_plain_default(look_up["text"]):
            return look_up[0]
        return f"{look_up[1]}{look_up['open']}{REDACTED_VALUE}{look_up['open']}"

    def hide_header(header: re.Match[str]) -> str:
        if is_open_text(header[2], "token"):
            return header[0]
        return f"{header[1]}{REDACTED_VALUE}"

    def _redact_text(text: str) -> str:
        redacted = text
        for secret in secrets:
            redacted = redacted.replace(secret, REDACTED_VALUE)
        if in_program:
            redacted = _AUTHORIZATION_TEXT_PATTERN.sub(hide_header, redacted)
        redacted = authorization.sub(rf"\1{REDACTED_VALUE}", redacted)
        redacted = bearer.sub(f"Bearer {REDACTED_VALUE}", redacted)
        if in_program:
            redacted = hide_settings_in_texts(_SETTING_LINE_PATTERN, redacted, REDACTED_VALUE)
            for pattern in _PROGRAM_PATTERNS:
                redacted = hide_after_names(
                    pattern,
                    redacted,
                    REDACTED_VALUE,
                    numbers=_numbers_about_tokens,
                    in_markdown=in_markdown,
                )
            if in_markdown:
                redacted = hide_quoted_settings(_QUOTED_SETTING_PATTERN, redacted, REDACTED_VALUE)
        else:
            redacted = assignment.sub(hide_assigned, redacted)
            redacted = _TYPED_ASSIGNMENT_PATTERN.sub(hide_assigned, redacted)
            redacted = _QUOTED_NAME_PATTERN.sub(hide_quoted, redacted)
            for pattern in (_FALLBACK_PATTERN, _CALL_DEFAULT_PATTERN):
                redacted = pattern.sub(rf"\1\g<open>{REDACTED_VALUE}\g<open>", redacted)
        if in_code:
            redacted = _LOOK_UP_DEFAULT_PATTERN.sub(hide_default, redacted)
        redacted = (
            _HIDDEN_URL_USERINFO_PATTERN if REDACTED_VALUE in text else URL_USERINFO_PATTERN
        ).sub(hide_userinfo, redacted)
        redacted = redact_private_keys(redacted)
        for pattern in _GENERIC_SECRET_PATTERNS:
            redacted = pattern.sub(REDACTED_VALUE, redacted)
        return redacted

    return _redact_text


def command_redactor(
    *, extra_secrets: tuple[str, ...] = (), shell: CommandShell | None = None
) -> Callable[[str], HiddenCommand]:
    """Hide secrets in commands, and never what else a command runs."""
    secrets = tuple(secret for secret in (*_env_secret_values(), *extra_secrets) if secret)

    def _known(text: str) -> str:
        for secret in secrets:
            text = text.replace(secret, REDACTED_VALUE)
        return text

    return lambda text: hide_in_command(
        text,
        _COMMAND_PATTERNS,
        known=_known,
        key_blocks=_PRIVATE_KEY_BLOCK_PATTERNS,
        mark=REDACTED_VALUE,
        key_mark=REDACTED_PRIVATE_KEY,
        shell=shell,
    )


def _hide_in_diff(lines: list[str]) -> list[str]:
    """Hide secrets in the text of a diff. Each line stays, with the sign it begins with: a person
    who is asked sees every line that comes or goes, and where a part of it is hidden."""
    lines = "\n".join(lines).split("\n")
    text = "\n".join(line[1:] for line in lines)
    for pattern in _PRIVATE_KEY_BLOCK_PATTERNS:
        text = pattern.sub(lambda key: re.sub(r"[^\n]+", REDACTED_PRIVATE_KEY, key[0]), text)
    redact = secret_text_redactor()
    shown = redact(text).split("\n")
    if len(shown) != len(lines):  # What was hidden went on over the end of a line.
        shown = [redact(line) for line in text.split("\n")]
    return [line[:1] + rest for line, rest in zip(lines, shown, strict=True)]


def hide_in_command_preview(preview: str, *, shell: CommandShell | None = None) -> HiddenCommand:
    """The preview of a request to run commands: the commands, or JSON with them in it."""
    if preview.lstrip().startswith("{"):
        try:
            fields = json.loads(preview)
        except ValueError:
            fields = None
        if isinstance(fields, dict):
            shown = redact_secrets(fields)
            diff = fields.get(CHANGED_LINES)
            if isinstance(diff, list) and all(isinstance(line, str) for line in diff):
                shown[CHANGED_LINES] = _hide_in_diff(diff)
            return HiddenCommand(json.dumps(shown, ensure_ascii=False))
    return command_redactor(shell=shell)(preview)


def redact_secrets(value: Any, *, extra_secrets: tuple[str, ...] = ()) -> Any:
    _redact_text = secret_text_redactor(extra_secrets=extra_secrets)
    _redact_command = command_redactor(extra_secrets=extra_secrets)

    def _walk(item: Any, *, key_hint: str = "") -> Any:
        if isinstance(item, str):
            if _SECRET_KEY_PATTERN.search(key_hint):
                return REDACTED_VALUE if item else item
            if key_hint in COMMAND_FIELDS:
                return _redact_command(item).text
            return _redact_text(item)
        if isinstance(item, list):
            return [_walk(child, key_hint=key_hint) for child in item]
        if isinstance(item, tuple):
            return [_walk(child, key_hint=key_hint) for child in item]
        if isinstance(item, dict):
            out: dict[str, Any] = {}
            asks_for = item.get("approval_kind")
            of_command = isinstance(asks_for, str) and asks_for in COMMAND_APPROVAL_KINDS
            for key, child in item.items():
                key_text = str(key)
                if _SECRET_KEY_PATTERN.search(key_text) and isinstance(child, str):
                    out[key_text] = REDACTED_VALUE if child not in (None, "") else child
                elif of_command and key_text in ("preview", "prompt_text"):
                    out[key_text] = (
                        hide_in_command_preview(child).text if isinstance(child, str) else child
                    )
                else:
                    out[key_text] = _walk(child, key_hint=key_text)
            return out
        return item

    return _walk(value)


def parse_request_line(line: str) -> ProtocolRequest:
    raw = line.rstrip("\n")
    if not raw.strip():
        raise ProtocolError("empty_request", "Request line is empty.")
    if len(raw.encode("utf-8", errors="replace")) > MAX_REQUEST_BYTES:
        raise ProtocolError("request_too_large", "Request exceeds the maximum supported size.")
    from ..host_actions import HostActionError
    from ..mcp.github_policy_json import validate_sidecar_frame

    try:
        validate_sidecar_frame(raw)
    except (ValueError, TypeError, RecursionError, HostActionError):
        raise ProtocolError("invalid_params", "Invalid GitHub repository policy frame.") from None
    try:
        # A host cuts long text by UTF-16 units, so it can end in half an emoji, which no file,
        # database or provider takes.
        payload = well_formed_json(json.loads(raw))
    except json.JSONDecodeError as e:
        raise ProtocolError("malformed_json", "Request is not valid JSON.") from e
    if not isinstance(payload, dict):
        raise ProtocolError("invalid_request", "Request must be a JSON object.")

    request_id_raw = payload.get("id")
    request_id: RequestId
    if request_id_raw is None or isinstance(request_id_raw, str | int):
        request_id = request_id_raw
    else:
        raise ProtocolError("invalid_request", "Request id must be a string, integer, or null.")

    version = str(payload.get("protocol_version") or "").strip()
    if version != PROTOCOL_VERSION:
        raise ProtocolError(
            "unsupported_protocol_version",
            f"Unsupported protocol_version: {version or '(missing)'}.",
            request_id=request_id,
        )

    method = str(payload.get("method") or "").strip()
    if not method:
        raise ProtocolError("invalid_request", "Request method is required.", request_id=request_id)

    params = payload.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ProtocolError(
            "invalid_request", "Request params must be an object.", request_id=request_id
        )

    return ProtocolRequest(
        id=request_id,
        method=method,
        params=params,
        protocol_version=version,
    )


def response_message(request_id: RequestId, result: dict[str, Any]) -> dict[str, Any]:
    return {
        "protocol_version": PROTOCOL_VERSION,
        "id": request_id,
        "ok": True,
        "result": redact_secrets(result),
    }


def disk_problem(error: BaseException) -> tuple[str, str] | None:
    """The code and message when a disk that is full or takes no writes is behind an error.

    The person can do something about it, so it is said whichever layer noticed it. The words are
    the system's own: they name no file, and the app knows them.
    """
    if is_disk_full(error):
        return "disk_full", "No space left on device."
    if is_disk_read_only(error):
        return "disk_read_only", "Read-only file system."
    return None


def unexpected_error(error: BaseException) -> tuple[str, str]:
    """The code and message for an error nobody expected, which must never carry its own text."""
    return disk_problem(error) or (
        "internal_error",
        "The IDE bridge encountered an unexpected internal error.",
    )


def error_message(
    request_id: RequestId,
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "id": request_id,
        "ok": False,
        "error": {
            "code": code,
            "message": str(redact_secrets(message)),
        },
    }
    if details:
        payload["error"]["details"] = redact_secrets(details)
    return payload


def dumps_message(payload: dict[str, Any]) -> str:
    return json.dumps(redact_secrets(payload), ensure_ascii=True, sort_keys=True) + "\n"


def _contains_secret_key(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            _is_secret_key(key) or _contains_secret_key(child) for key, child in value.items()
        )
    if isinstance(value, list | tuple):
        return any(_contains_secret_key(child) for child in value)
    return False


def _is_secret_key(key: object) -> bool:
    lowered = str(key).lower()
    if lowered in {"api_key_env"}:
        return False
    return any(
        marker in lowered
        for marker in ("api_key", "token", "secret", "password", "credential", "authorization")
    )


def reject_inline_secrets(params: dict[str, Any], *, request_id: RequestId) -> None:
    if not _contains_secret_key(params):
        return
    raise ProtocolError(
        "inline_secret_rejected",
        "Secrets must be provided through configured Alysis Code credential sources, not IDE protocol params.",
        request_id=request_id,
    )
