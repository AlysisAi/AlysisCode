"""What of a value in program code can be a secret, and what is only code.

In a settings file whatever stands behind "password" can be the password. In program code a value
without quotes says where the secret comes from ("await login()", "request.token", "number"), so
only a text in quotes, or something that looks made by a machine, can be the secret itself.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from itertools import pairwise

_CHOSEN_NAME = re.compile(r"(?i)pass(?:word|wd|phrase|code)|pwd|credential|secret")
_SECRET_WORDS = r"(?:api[_-]?key|token|secret|password|passphrase|passcode|passwd|credential)s?"
_SECRET_WORD = re.compile(_SECRET_WORDS, re.I)
_WORDS = re.compile(r"[^\W\d_]+(?:[-_.:/ ]+[^\W\d_]+)*")
_SETTING = re.compile(r"[A-Z]+(?:_[A-Z]+)+")
# "xxxxx-xxxx", "****" and "…" stand in for a secret.
_PLACEHOLDER = re.compile(r"(?=.{3}|…)(?:([^\W\d_])\1*(?:[-_.]+\1+)*|[*.\-_…]+)")
# "{token}", "${TOKEN}", "#{token}", "%s": the secret is put in while the program runs.
_FILLED_IN = re.compile(
    r"(?:\$?\{\{[^{}\"'`]*\}\}|[$#%]?\{[^{}\"'`]*\}|%[a-z]|\$[^\W\d]\w*|[\s:/@.\-])+"
)
# What can be the secret itself there, as in "$ommerRegen24", "{hunter2}" and "${TOKEN:-hunter2}".
_BEHIND_A_DOLLAR = re.compile(r"\$([^\W\d]\w*)")
_IN_BRACES = re.compile(r"(?<![$#%{])\{([^{}]+)\}")
_WITHOUT_A_VALUE = re.compile(r"\$\{\w+:?[-=]([^{}]*)\}")
_PLAIN_ADDRESS = re.compile(
    r"https?://(?:[^\W\d_]+|\{\w*\})(?:[.\-](?:[^\W\d_]+|\{\w*\}))*(?::\d{1,5})?(?:/(?:v\d{1,2}|\.?[^\W\d]+(?:[.\-][^\W\d]+)*))*/?"
)
# The kinds of values, and the values that stand for none.
_KIND_WORDS = frozenset(
    "string number boolean object undefined function symbol bigint bearer basic none null".split()
)
_LITERAL = re.compile(
    r"[A-Za-z]{0,2}(?P<quote>[\"'`])(?P<text>(?:\\[^\n]|(?!(?P=quote))[^\\\n])*+)(?P=quote)"
)
_VALUE_SIGN = re.compile(r"[^\s,;&]")
_NAME = r"[^\W\d]\w*"
# How a value that isn't a text begins: with a bracket or with a name.
_CODE_START = re.compile(
    rf"(?:[!~*&@$#%+\-.]{{0,3}}[(\[{{<]|%[a-z]\b|[!~*&@$-]{{0,2}}(?P<path>{_NAME}(?:(?:\?\.|\.|::|->){_NAME})*+)"
    r"(?P<next>[(\[<?.]|))"
)
_NUMBER = re.compile(r"-?\d{1,4}(?!\w|\.\d)")
_SMALL_NUMBER = re.compile(r"-?\d{1,3}(?!\w|\.\d)")
# "Winter!24" is somebody's password also where the code around it has no quotes.
_ODD_MIX = re.compile(r"[!@#$%^*~\-+/]\w*\d")
_RUN = re.compile(r"[^\W\d]+|\d+")
_WORD = re.compile(r"\w{8,}")
# The end of a line with an open bracket and the beginning of the next, with the sign of a patch.
_LINE_BREAK = r"[^\S\n]{0,8}\r?\n[-+ ]?[^\S\n]{0,80}"
_LAST_ARGUMENT = re.compile(
    rf",(?:{_LINE_BREAK}|[^\S\n]{{0,8}})"
    rf"(?=[bB]?[\"'`][^\"'`\n]*[\"'`][^\S\n]{{0,8}},?(?:{_LINE_BREAK}|[^\S\n]{{0,8}})\))"
)
_NEXT_LINE_OF_CALL = re.compile(
    rf"{_LINE_BREAK}(?=[A-Za-z]{{0,2}}[\"'`]|{_NAME}(?:\.{_NAME})*+[^\S\n]{{0,8}},)"
)
_NEXT_ENTRY = re.compile(r",[^\S\n]{0,8}(?=[A-Za-z]{0,2}[\"'`])")
_CALL = re.compile(r"[\w)\]]\(\Z")
_INDEX = re.compile(r"\w\[\Z")
# A pair in braces: '{"type": "string"', ', "bob": "…"' and "{bob: '…'". Its value can be code too.
_PAIR = re.compile(
    r"[{,][^\S\n]{0,8}(?P<row>\n[-+ ]?[^\S\n]{0,80})?"
    r"(?:[A-Za-z]{0,2}(?P<quote>[\"'`])(?P<field>(?:\\[^\n]|(?!(?P=quote))[^\\\n])*+)(?P=quote)"
    r"|[\w$]{1,80})[^\S\n]{0,8}(?::(?!:)|=>)[^\S\n]{0,8}"
)
_PLAIN_CODE = re.compile(r"[\w.$]*")
# "passwords" and "secretsByUser" hold many, a "password" in braces mostly says what a field is.
_NAME_OF_MANY = re.compile(r"(?i:pass(?:word|wd|phrase|code)|pwd|secret)[sS](?![a-z])")
# "O365Credentials" is a type, "_1" a value that nobody uses.
_NAME_WITH_DIGITS = re.compile(rf"_\d{{1,2}}|\w*{_SECRET_WORDS}", re.I)
# What stands before a name in its line and says whether the name is part of a text in quotes.
_QUOTES = re.compile(r"\\.|[\"'`]|(?:(?<=[\s+\-])|\A|^)(?:#|//|/?\*|--|<!--)(?=\s)", re.M)
_VALUE_IN_TEXT = re.compile(r"[^\s,;&\"'`]+")
# In a text the quote of a value can have a backslash: "Password=\"…\"".
_QUOTED_IN_TEXT = re.compile(
    r"[A-Za-z]{0,2}(?P<quote>\\{0,3}[\"'`])(?P<text>(?:(?!(?P=quote))(?:\\[^\n]|[^\\\n]))*+)"
)
_WORD_START = re.compile(r"[\w$]")
# Texts that can go over several lines, and before them whatever else can hold their signs. None
# goes on into the next part of a patch.
_LONG_TEXT = re.compile(
    r"\\.|(?:(?<=[\s+\-])|\A)(?:#|//)[^\n]*"
    r"|(?P<text>\"{3}(?:[^\"\\\n]|\\.|\"(?!\"\")|\n(?!@@ ))*+\"{3}"
    r"|'{3}(?:[^'\\\n]|\\.|'(?!'')|\n(?!@@ ))*+'{3}"
    r"|`(?:[^`\\\n]|\\.|\n(?!@@ ))*+`)"
    r"|\"(?:[^\"\\\n]|\\.)*+\"|'(?:[^'\\\n]|\\.)*+'",
    re.S,
)
# No line of code is read further than this for one value, or back from one name.
_LONGEST_VALUE = 2_000
_LONGEST_WAY_BACK = 300


def _same_words(one: str, other: str) -> bool:
    return re.sub(r"[\W_]+", "", one).casefold() == re.sub(r"[\W_]+", "", other).casefold()


def _looks_generated(word: str) -> bool:
    return len(_RUN.findall(word)) >= 5 or (word.isdigit() and len(word) > 7)


def _is_filled_in(text: str, name: str) -> bool:
    """Whether the secret behind ``name`` is put into the text while the program runs."""
    if not _FILLED_IN.fullmatch(text):
        return False
    chosen = _CHOSEN_NAME.search(name) is not None
    return (
        all(is_open_text(word, name, in_call=True) for word in _BEHIND_A_DOLLAR.findall(text))
        and all(_is_code(code, chosen) for code in _IN_BRACES.findall(text))
        and all(is_open_text(default, name) for default in _WITHOUT_A_VALUE.findall(text))
    )


def _names_a_secret(text: str) -> bool:
    """Whether a text is the name of a secret, as "token" and "account.password" are."""
    if not _WORDS.fullmatch(text):
        return False
    return _SECRET_WORD.fullmatch(text) is not None or (
        _SECRET_WORD.search(text) is not None and re.search(r"[-_.:/ ]", text) is not None
    )


def is_open_text(text: str, name: str, *, in_call: bool = False) -> bool:
    """Whether a text in quotes behind the name of a secret can't be the secret itself.

    ``in_call`` is for a text in the brackets of a call: there it often names what is looked up.
    """
    if not text or len(text) > _LONGEST_VALUE:
        return not text
    if _PLACEHOLDER.fullmatch(text) or _PLAIN_ADDRESS.fullmatch(text) or _is_filled_in(text, name):
        return True
    if text.casefold() in _KIND_WORDS or _same_words(text, name.rpartition(".")[2]):
        return True
    if in_call and not _CHOSEN_NAME.search(name) and not re.search(r"\d", text):
        # Machines put digits into what they make.
        return True
    if not _WORDS.fullmatch(text):
        return False
    if _CHOSEN_NAME.search(name):
        # People choose words for their passwords too.
        return in_call and (_names_a_secret(text) or _SETTING.fullmatch(text) is not None)
    return in_call or _names_a_secret(text)


def _is_code(value: str, chosen: bool) -> bool:
    if (_SMALL_NUMBER if chosen else _NUMBER).match(value):
        return True
    start = _CODE_START.match(value)
    if start is None:
        return False
    if any(_looks_generated(word) for word in _WORD.findall(value)):
        return False
    path = start["path"]
    if path is None or start["next"] == "(":
        return True
    if _ODD_MIX.search(value):
        return False
    parts = re.split(r"\?\.|\.|::|->", path)
    return any(not re.search(r"\d", part) or _NAME_WITH_DIGITS.fullmatch(part) for part in parts)


def _hide_in_pairs(text: str, start: int, name: str, mark: str) -> tuple[str, int]:
    """The pairs in braces at ``start`` with their secrets hidden, and where the last of them ends.
    Nothing where there is none, or where it is about a secret with a name of its own.

    Either half can be the secret: '{"admin": "…"}', '{"…": "admin"}'.
    """
    many = _NAME_OF_MANY.search(name) is not None
    shown = ""
    at = start
    while (pair := _PAIR.match(text, at)) and pair.end() - start < _LONGEST_VALUE:
        field = pair["field"]
        if _names_a_secret(field or "") or (not many and (field is None or pair["row"])):
            break
        value = _LITERAL.match(text, pair.end())
        if value is not None:
            begins, end = value.span("text")
            # Words with spaces between them tell the person what to do.
            is_open = is_open_text(value["text"], name, in_call=True) or (
                not many and re.search(r"\s", value["text"]) is not None
            )
        else:
            code = _PLAIN_CODE.match(text, pair.end())
            begins, end = code.span()
            is_open = not code[0] or _is_code(code[0], chosen=True)
        # In a pair of ordinary words nothing says which of them is the secret.
        is_field = not many and is_open and _WORDS.fullmatch(field)
        if field is None or is_field or is_open_text(field, name, in_call=True):
            shown += text[at:begins]
        else:
            shown += text[at : pair.start("field")] + mark + text[pair.end("field") : begins]
        shown += text[begins:end] if is_open else mark
        at = end
        if value is not None:
            shown += value["quote"]
            at = value.end()
        if not many:
            break
    return shown, at


def hide_in_value(
    text: str, start: int, name: str, mark: str, *, in_markdown: bool = False
) -> tuple[str, int]:
    """The value that begins at ``start`` with its secrets hidden, and where it ends."""
    chosen = _CHOSEN_NAME.search(name) is not None
    if chosen and text[start] == "{":
        pairs, end = _hide_in_pairs(text, start, name, mark)
        if end > start:
            return pairs, end
    limit = min(len(text), start + _LONGEST_VALUE)
    shown: list[str] = []
    code: list[str] = []
    in_call = False
    open_brackets = open_braces = 0
    line_breaks = ""
    at = start
    while at < limit:
        if open_brackets > 0 and code[0] == "[" and (entry := _NEXT_ENTRY.match(text, at)):
            # The next of 'PASSWORDS = ["…", "…"]'.
            shown.append(entry[0])
            at = entry.end()
        last = _LAST_ARGUMENT.match(text, at) if open_brackets > 0 else None
        if last is not None and (argument := _LITERAL.match(text, last.end())) is not None:
            # What a look-up gives when it finds nothing: 'getenv("DB_PASSWORD", "…")'. Behind a
            # name it is the key of a call too, 'sign(data, "…")', or says what the name stands for.
            shown.append(last[0])
            line_breaks += last[0].lstrip(",")
            said = argument["text"]
            if code[-1] != " " and (is_open_text(said, name) or _names_a_secret(said)):
                shown.append(argument[0])
            else:
                shown += [text[last.end() : argument.start("text")], mark, argument["quote"]]
            at = argument.end()
            continue
        # "sign(&data" goes on, "?token=…&page=2" doesn't.
        by_address = open_brackets > 0 and text[at] == "&" and _is_code("".join(code), chosen)
        if not by_address and not _VALUE_SIGN.match(text, at):
            break
        if in_markdown and text[at] == "`" and at > start and open_brackets + open_braces <= 0:
            break  # The end of the code that the text quotes.
        begins = at == start or not (text[at - 1].isalnum() or text[at - 1] == "_")
        literal = _LITERAL.match(text, at) if begins or text[at] in "\"'`" else None
        if literal is None:
            shown.append(text[at])
            code.append(text[at])
            in_call = in_call or text[at] in "(["
            open_brackets += (text[at] in "([") - (text[at] in ")]")
            open_braces += (text[at] == "{") - (text[at] == "}")
            at += 1
            if _CALL.search("".join(code[-2:])) and (row := _NEXT_LINE_OF_CALL.match(text, at)):
                if code[0] != " " and not _is_code("".join(code), chosen):
                    # The next line is read by itself.
                    shown, code = [mark], ["f", "("]
                shown.append(row[0])
                line_breaks += row[0]
                at = row.end()
            continue
        before = "".join(code)
        # 'Credential["id"]' is the type of a field, 'row["token"]' one of many values, and in
        # '{"type": "string"}' the first text is a name.
        of_field = _INDEX.search(before) or (before == "{" and _PAIR.match(text, at - 1))
        named = of_field and _WORDS.fullmatch(literal["text"])
        near = name + before if in_call else name
        if named or is_open_text(literal["text"], near, in_call=in_call):
            shown.append(literal[0])
        else:
            shown.append(text[at : literal.start("text")] + mark + literal["quote"])
        code.append(" ")
        at = literal.end()
    if code and code[0] != " " and not _is_code("".join(code), chosen):
        # The lines stay as many as they were, or their numbers would no longer fit.
        return mark + line_breaks, at
    return "".join(shown), at


def _text_around(text: str, at: int, *, in_markdown: bool = False) -> str:
    """The sign that begins the text or the comment the name at ``at`` is a part of, as in
    '"Server=db;Password=…"' and "# password: …". Empty where the name stands in the code."""
    line = text.rfind("\n", max(0, at - _LONGEST_WAY_BACK), at) + 1
    comment = open_quote = outside = ""
    in_quoted_code = False
    for sign in _QUOTES.findall(text, line or max(0, at - _LONGEST_WAY_BACK), at):
        if in_markdown and sign == "`":
            # What it holds is code, and what stands outside is another matter.
            in_quoted_code = not in_quoted_code
            comment, outside = ("", comment) if in_quoted_code else (outside, "")
            open_quote = ""
        elif open_quote:
            open_quote = "" if sign == open_quote else open_quote
        elif sign in ('"', "'", "`"):
            open_quote = sign
        elif sign[0] != "\\":
            comment = comment or sign
    return open_quote or comment


def _hide_in_text(
    text: str, start: int, name: str, mark: str, around: str, *, in_markdown: bool = False
) -> tuple[str, int]:
    """The value at ``start`` with its secret hidden, and where it ends, in the text or the comment
    that ``around`` begins."""
    in_quotes = around in ('"', "'", "`")
    quoted = _QUOTED_IN_TEXT.match(text, start)
    # The same sign ends the text, as in "'password=' + value", unless a word begins behind it.
    if quoted and (quoted["quote"] != around or _WORD_START.match(text, quoted.start("text"))):
        begins = quoted.start("text")
        said = quoted["text"].partition(around)[0] if in_quotes else quoted["text"]
        # What a comment holds is code that was in use. A text can be about anything, as in
        # "WHERE token_type='output'".
        is_open = is_open_text(said, name, in_call=in_quotes)
        return text[start:begins] + (said if is_open else mark), begins + len(said)
    value = _VALUE_IN_TEXT.match(text, start)
    if value is None:
        return "", start
    if _is_filled_in(value[0], name):
        return value[0], value.end()
    end = value.end()
    if len(re.findall(r"[(\[]", value[0])) > len(re.findall(r"[)\]]", value[0])):
        # What is in the brackets goes on: '# password = getenv(NAME, "…")', '# passwords = ["…"]'.
        end = max(end, hide_in_value(text, start, name, mark, in_markdown=in_markdown)[1])
        if (in_quotes and around in text[value.end() : end]) or "\n" in text[start:end]:
            end = value.end()
    return mark, end


def _name_in(head: str) -> str:
    name = re.search(r"[\w.\-]+", head)
    return name[0] if name else head


def hide_settings_in_texts(setting: re.Pattern[str], text: str, mark: str) -> str:
    """Hide the passwords in the settings that a text over several lines holds.

    ``setting`` finds a line with a name and its sign as the first group and a ``word`` alone
    behind them. In the code itself such a word is a name.
    """

    def hide(line: re.Match[str]) -> str:
        name = _name_in(line[1])
        if not _CHOSEN_NAME.search(name) or is_open_text(line["word"], name, in_call=True):
            return line[0]
        return line[0].removesuffix(line["word"]) + mark

    return _LONG_TEXT.sub(
        lambda found: setting.sub(hide, found[0]) if found["text"] else found[0], text
    )


def hide_quoted_settings(setting: re.Pattern[str], text: str, mark: str) -> str:
    """Hide the passwords in the settings that a text about code quotes. ``setting`` finds them as
    in ``hide_settings_in_texts``."""

    def hide(quoted: re.Match[str]) -> str:
        word = quoted["word"]
        # A word with a capital inside is a name that somebody gave in the code: "SecretStr".
        in_humps = any(one.islower() and next_one.isupper() for one, next_one in pairwise(word))
        if in_humps or is_open_text(word, _name_in(quoted[1]), in_call=True):
            return quoted[0]
        return quoted[1] + mark

    return setting.sub(hide, text)


def is_plain_default(text: str) -> bool:
    """Whether what a look-up gives when it finds nothing is a word or an address, not a key."""
    if not re.search(r"\d", text) or _NAME_WITH_DIGITS.fullmatch(text):
        return True
    if _is_filled_in(text, ""):
        return True
    return any(shape.fullmatch(text) for shape in (_PLAIN_ADDRESS, _PLACEHOLDER))


def hide_after_names(
    pattern: re.Pattern[str],
    text: str,
    mark: str,
    *,
    numbers: Callable[[str], tuple[re.Pattern[str], ...]],
    in_markdown: bool = False,
) -> str:
    """Hide the secrets in the values behind the names that ``pattern`` finds as its first group.

    ``numbers`` gives the numbers that a name can stand for without being the name of a secret.
    ``in_markdown`` is for a text that quotes code between backticks.
    """
    parts: list[str] = []
    done = 0
    match = pattern.search(text)
    while match is not None:
        start = match.end(1)
        name = _name_in(match[1])
        around = ""
        if text[at := match.start(1)] not in "\"'\\":
            if in_markdown and text.startswith("`", at + len(name)):
                at += len(name) + 1  # In "`password`: …" the value stands outside the code.
            around = _text_around(text, at, in_markdown=in_markdown)
        if text.startswith(mark, start):
            end = start + len(mark)
            shown = mark
        elif around:
            shown, end = _hide_in_text(text, start, name, mark, around, in_markdown=in_markdown)
        elif any(number.match(text, start) for number in numbers(name)):
            shown, end = "", start
        else:
            shown, end = hide_in_value(text, start, name, mark, in_markdown=in_markdown)
        parts += [text[done:start], shown]
        done = max(end, start)
        match = pattern.search(text, max(done, match.start() + 1))
    return "".join([*parts, text[done:]])
