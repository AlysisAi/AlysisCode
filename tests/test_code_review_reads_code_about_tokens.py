"""A review hides secrets, not the code around them, and the model knows what the marker is."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from alysis_code.code_review import (
    ChatReviewerClient,
    CodeReviewEngine,
    ReviewRequest,
    _redact_review_text,
)
from alysis_code.llm.output_limit import EXPECTED_REPLY_TOKENS
from alysis_code.llm.types import LLMResponse


@pytest.mark.parametrize("path", ["", "app.py", "λογαριασμός.ts", "Ρυθμίσεις.json"])
@pytest.mark.parametrize(
    "line",
    [
        '+    "max_output_tokens": 384_000,',
        "+  maxTokens: 200000,",
        "+όριο_tokens = 1_048_576",
        '+    "context_window_tokens": 1_048_576,',
        "+    assert meta.context_window_tokens == 232_000",
        '+    "input_cost_per_token": 0.00000044,',
        '+    "price_per_token": 4.4e-07,',
        "+    output_cost_per_token=1.0,",
        "+    assert meta.output_cost_per_token == 0.000_012",
        "+    def run(self, *, cancellation_token: Any = None) -> int:",
        "+    token: unknown,",
        "+    await rpc('finish', {p_id: job.id, p_token: claim.token, p_done: true});",
        "+    await rpc('finish', {p_id:job.id,p_token:token});",
        "+    AND lease_token=p_token AND lease_until > now()",
        "+    запись_token = новый_token",
        "+    apiKey: settings.apiKey,",
    ],
)
def test_ordinary_code_about_tokens_reaches_the_reviewer(line: str, path: str) -> None:
    assert _redact_review_text(line, path) == line


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        ('+token = "q8Zr1Lw0Vx"', "q8Zr1Lw0Vx"),
        ("+TOKEN=q8Zr1Lw0Vx", "q8Zr1Lw0Vx"),
        ("+api_key: 48213377", "48213377"),
        ("+token: 482_133", "482_133"),
        ('+"access_token": 482133', "482133"),
        ("+token=0.48213377", "0.48213377"),
        ("+password: 0.482133", "0.482133"),
        ("+password_per_token: 0.482133", "0.482133"),
        ("+password: mytoken", "mytoken"),
        ("+secret: Any", "Any"),
        ("+client_secret=token", "=token"),
        ("+token: token)x7Kq", "x7Kq"),
        ("+token: my-token", "my-token"),
        ("+token: a7f3token", "a7f3token"),
        ('+{p_token:token}.password="hunter2"', "hunter2"),
        ("+max_tokens = 384_000)x7Kq", "x7Kq"),
        ("+κωδικός_token = 'ήλιος77'", "ήλιος77"),
    ],
)
def test_a_secret_in_a_patch_stays_hidden(line: str, secret: str) -> None:
    assert secret not in _redact_review_text(line)


@pytest.mark.parametrize(
    "line",
    [
        '+  answer.data.refresh_token = "refresh_token";',
        "+  const tokenInfo = await renewTokens(account);",
        "+const readToken = async (source: () => any, owner: string) => {",
        "+const tokenSchema = z.object({",
        "+  credential: AccountCredential | null,",
        "+  return tokens.map((token: string) => token.id);",
        "+  token.owner === row?.owner",
        "+  this.secret = secret;",
        "+  password: call?.meetingPassword,",
        "+  credentialId: active ? own.id : 0,",
        '+  if (typeof keys.client_secret === "string") {',
        "+  UserCredential next = new UserCredential(user, 30);",
        '+  String storePassword = (String) config.get("client-store-password");',
        "+  Authorization: authHeader,",
        '+  throw new Error("Bearer authentication is required here");',
        '+    example = "Authorization: Bearer YOUR_ACCESS_TOKEN"',
        '+    header = "Bearer " + currentCredential',
        '+    headers = {"Authorization": f"Bearer {token}"}',
        '+    body = f"access_token={access_token}"',
        '+    return {"access_token": payload["access_token"]}',
        '+    access_token = "xxxxx-xxxxxxxx-xxxx"',
        '+    password = os.getenv("DB_PASSWORD")',
        '+    url = f"https://{user}:{password}@{host}/"',
        '+  return fmt.Errorf("no credentials: %w", err)',
        "+    κωδικός_token = διάβασε_token(χρήστης)",
        "+    if not access_token:\n+        raise PermissionError()",
        "+export const HAS_SECRET =\n+  process.env.SHARED_SECRET && enabled;",
        "+const renew = async (o365Credentials: O365Credentials) => {",
        '+async (answer: Answer, credentialId: Credential["id"]) => {',
        "+  const { credential: _, credentials: _1, ...app } = stored;",
        '+    "access_token_url": "https://{}/oauth/access_token".format(host),',
        '+    key = os.getenv("API_KEY", "")',
        '+    label("token", "Dein Schlüssel")',
        '+NAMES = (\n+    "_token",\n+    "_λέξη2",\n+)',
        '+if name.startswith(("secret.", "secrets2.")):',
        "+TOKEN = re.compile(\n+    r'(?P<text>[^+]++|\\Z)'\n+)",
        '+    url = settings.get("token_url", "https://login.example/oauth/token")',
        '+    token: readName(object.token, "runtime lock.token"),',
        '+    fields = config["passwords"]["Σύνδεση"]',
        "+    TOKEN_KINDS = ['access', 'refresh']",
        '+  "password": {"type": "string"},',
        '+  "password": {"required": true},',
        '+  "password": {"description": "Ο κωδικός σου", "type": "string"},',
        '+  passwords = {"DB_PASSWORD": settings.db_password}',
        "+    line = 'password = \"' + value + '\"'",
        "+    line = 'password='+value",
        "+    line = f\"password='{password}'\"",
        "+    rows = query(\"WHERE token_type='output' AND day > now()\")",
        '+# "Passwords:" has one on each line below it, also where they aren\'t set in.',
        '+# token = "refresh_token"',
        '+# password = "", \'password = "…"\'',
        '+  credentials = {"χρήστης": name, "source": source}',
        '+    scope = credential.get_token("https://vault.example/.default")',
        '+    api_key_env = optional(params, "api_key_env")',
        '+    password = settings.get(section, "db_password")',
        '+    password = settings.get(\n+        section,\n+        "DB_PASSWORD",\n+    )',
        '+    check(token=read("x").strip(), "Zustand 7")',
        '+    count_tokens=COUNTERS.get(\n+        protocol,\n+        "none",\n+    ),',
    ],
)
def test_program_code_about_secrets_reaches_the_reviewer_whole(line: str) -> None:
    assert _redact_review_text(line, "src/λογαριασμός.ts") == line


SECRETS = ["q8Zr1Lw0Vx", "hunter2", "Winter!2024", "ήλιος77", "4f9a1b22c7de88aa01"]


@pytest.mark.parametrize("secret", SECRETS)
@pytest.mark.parametrize("name", ["password", "userPassword", "API_KEY", "self.token", "secret"])
@pytest.mark.parametrize(
    "line",
    [
        '+{name} = "{secret}"',
        "+const {name}: string = '{secret}';",
        "+{name}: str | None = '{secret}'",
        "+{name} = `{secret}`",
        '+  "{name}": "{secret}",',
        '+{name} =\n+    "{secret}"',
        '+{name} = Key.of("{secret}").trim()',
        '+{name} = ["{secret}"]',
        '+{name} = [1, "{secret}"]',
        '+{name}s = ["token", "{secret}", "{secret}"]',
        '+{name} = getenv("APP_VALUE", "{secret}")',
        '+{name} = getenv(APP_VALUE, "{secret}")',
        "+const {name} = jwt.sign(payload, '{secret}');",
        "+{name} = ключ.подписать(данные, '{secret}')",
        '+let {name} = sign(&payload, b"{secret}");',
        '+{name} = getenv(\n+    settings.NAME,\n+    "{secret}",\n+)',
        "+{name} = env.VALUE || '{secret}'",
        '+connect(host, {name}="{secret}")',
        '+connect("Server=db;{name}={secret};Port=1")',
        "+{name} = {secret}",
        "+# {name}: {secret}",
        '+# {name} = "{secret}"',
        "+// const {name}: string = '{secret}';",
        "+// const {name} = jwt.sign(payload, '{secret}');",
        '+# {name} = getenv(APP_VALUE, "{secret}")',
        '+# {name}s = ["{secret}", "{secret}"]',
        "+/* Δες: {name} = `{secret}` */",
        "+connect(\"host=db {name}='{secret}'\")",
        '+connect("host=db {name}=\\"{secret}\\"")',
        '+raise Error(`It\'s set by {name} = "{secret}"`)',
        "+It's set by {name} = '{secret}'",
        '+{name} = Key(\n+    "{secret}"\n+)',
        '+value = environ.get("{name}", "{secret}")',
        "+value = config('{name}', default='{secret}')",
        '+value = environ.get(\n+    "{name}",\n+    "{secret}",\n+)',
        '+value = environ.get("{name}") or "{secret}"',
        '+const value = process.env.{name} ?? "{secret}";',
    ],
)
def test_a_secret_in_program_code_stays_hidden(line: str, name: str, secret: str) -> None:
    shown = _redact_review_text(line.format(name=name, secret=secret), "app.py")
    assert secret not in shown and "<redacted>" in shown


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        ('+password = "sunshine"', "sunshine"),
        ('+password = SecretText("sunshine")', "sunshine"),
        ('+password = os.environ.get(PASSWORD_VARIABLE, "sunshine")', "sunshine"),
        ("+const token = jwt.sign(payload, 'sunshine');", "sunshine"),
        ("+PASSWORDS = ['sunshine', 'dragon']", "sunshine"),
        ("+PASSWORDS = ['sunshine', 'dragon']", "dragon"),
        ("+κωδικοί_passwords = ['ήλιος']", "ήλιος"),
        ('+passwords = {"sunshine"}', "sunshine"),
        ('+passwords = {"hunter2": "anna"}', "hunter2"),
        ('+passwords = {"sunshine": "anna"}', "sunshine"),
        ('+passwords = {"anna": "sunshine"}', "sunshine"),
        ('+passwords = {"anna": "dragon", "Ελένη": "sunshine"}', "sunshine"),
        ('+secrets = {"db": load(name), "mail": 482133}', "db"),
        ('+secrets = {"db": db_secret, "mail": "sunshine"}', "sunshine"),
        ("+const passwords = {anna: 'dragon', bob: 'sunshine'};", "sunshine"),
        ('+passwords = {\n+    "anna": "dragon",\n+    "bob": "sunshine",\n+}', "sunshine"),
        ('+passwordsByUser = {"anna" => "sunshine"}', "sunshine"),
        ('+password_owner = {"sunshine": "anna"}', "sunshine"),
        ('+  "password": {"anna": "sunshine"},', "sunshine"),
        ("+# password: sunshine", "sunshine"),
        ('+# password = "sunshine"', "sunshine"),
        ("+// κωδικός_password: 'ήλιος',", "ήλιος"),
        ('+# api_key = "sunshine"', "sunshine"),
        ("+connect(\"host=db password='sunshine'\")", "sunshine"),
        ('+connect("https://example.com/feedback?token=x")', "=x"),
        ('+connect("Password=sunshine;Port=1")', "sunshine"),
        ('+url = "https://ann:sunshine@db.example/x"', "sunshine"),
        ('+secret = "https://hooks.example/T00/q8Zr1Lw0Vx"', "q8Zr1Lw0Vx"),
        ("+Authorization: Bearer q8Zr1Lw0Vx77", "q8Zr1Lw0Vx77"),
        ("+passcode = 48213377", "48213377"),
        ("+password_tokens = 482133", "482133"),
        ("+backup_tokens = 4821337799", "4821337799"),
        ("+token = 482_133", "482_133"),
        ("+token = 0.48213377", "0.48213377"),
        ('+headers = {"Authorization": "Bearer abcdefghijklmnop"}', "abcdefghijklmnop"),
        ("+headers.set('authorization', 'bearer qwertzuiop.asdfghjkl')", "qwertzuiop"),
        ('+run("curl -H \\"Authorization: Bearer abcdefghijklmnop\\" x")', "abcdefghijklmnop"),
        ("+const header = `Authorization: abcdefghijklmnop`", "abcdefghijklmnop"),
    ],
)
def test_a_password_of_plain_words_stays_hidden_in_program_code(line: str, secret: str) -> None:
    assert secret not in _redact_review_text(line, "app.py")


PATHS = ["app.py", "λογαριασμός.ts", "settings.yml", "Ρυθμίσεις.json", ".env", "deploy.sh", ""]


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    ("line", "secret"),
    [
        ("+password: '$ommerRegen24'", "ommerRegen24"),
        ("+PASSWORD='$ommerregen'", "ommerregen"),
        ('+  "password": "$ήλιος77",', "ήλιος77"),
        ('+  "password_hash": "$apr1$x7Kq$q8Zr1Lw0Vx",', "q8Zr1Lw0Vx"),
        ("+access_token = '$q8Zr1Lw0Vx'", "q8Zr1Lw0Vx"),
        ("+password: '{hunter2}'", "hunter2"),
        ('+DB_PASSWORD="${DB_PASSWORD:-sunshine}"', "sunshine"),
        ('+connect("Server=db;Password=$ommerRegen24;Port=1")', "ommerRegen24"),
        ('+value = environ.get("APP_SECRET", "$ommerRegen24")', "ommerRegen24"),
    ],
)
def test_a_secret_that_looks_like_a_variable_stays_hidden(
    line: str, secret: str, path: str
) -> None:
    assert secret not in _redact_review_text(line, path)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    "line",
    [
        '+password="$password"',
        '+APP_PASSWORD="$DB_PASSWORD"',
        '+APP_TOKEN="$token"',
        '+APP_PASSWORD="${DB_PASSWORD}"',
        '+APP_PASSWORD="${DB_PASSWORD:-}"',
        '+  "access_token": "{user.token}",',
        '+  "password": "{}",',
        "+password: '{0}:{1}'",
        "+password: '{{ κωδικός }}'",
        "+password: '%s'",
    ],
)
def test_a_value_that_is_filled_in_later_reaches_the_reviewer(line: str, path: str) -> None:
    assert _redact_review_text(line, path) == line


def test_a_value_without_quotes_stays_hidden_where_it_is_a_text() -> None:
    for path in ("settings.yaml", "app.properties", "deploy.sh", "notes.md", ""):
        assert "sunshine" not in _redact_review_text("+password: sunshine", path)
    line = "+  password: ${{ secrets.APP_PASSWORD }}"
    assert _redact_review_text(line, "build.yml") == line
    line = "+  password: ${{ secrets.APP_PASSWORD || 'sunshine' }}"
    assert "sunshine" not in _redact_review_text(line, "build.yml")
    # A name without a value doesn't take the next line with it.
    assert _redact_review_text("+APP_TOKEN=\n+APP_HOST=x", "app.properties").endswith("APP_HOST=x")


@pytest.mark.parametrize("quotes", ['"""', "'''", "`"])
@pytest.mark.parametrize("line", ["password = {}", "DB_PASSWORD={}", "  export DB_PASSWORD={}"])
@pytest.mark.parametrize("word", ["sunshine", "ήλιος", "sonne-regen"])
def test_a_setting_in_a_text_over_lines_stays_hidden(quotes: str, line: str, word: str) -> None:
    setting = line.format(word)
    shown = _redact_review_text(f"+x = {quotes}\n+[db]\n+{setting}\n+{quotes}\n", "λ.py")
    assert shown == f"+x = {quotes}\n+[db]\n+{line.format('<redacted>')}\n+{quotes}\n"


@pytest.mark.parametrize(
    "code",
    [
        # Outside such a text a word is a name.
        '+x = """a"""\n+password = value\n+y = """b"""\n',
        "+# don't `\n+password = value\n+# `\n",
        "+x = '`'\n+password = value\n+y = '`'\n",
        # A part of a patch can end in the middle of a text.
        '@@ -1 +1 @@\n+x = """\n@@ -9 +9 @@\n+password = value\n+y = """b"""\n',
        # And in one a word can say what stands there.
        '+"""\n+password: str\n+κωδικός_token: Schlüssel\n+password = db_password\n+"""\n',
    ],
)
def test_a_name_behind_a_password_reaches_the_reviewer(code: str) -> None:
    assert _redact_review_text(code, "app.py") == code


@pytest.mark.parametrize("start", ["Key", "a1b2c3d4e5f6", "f(q8Zr1Lw0Vx7Kd)", "λ2"])
@pytest.mark.parametrize("secret", SECRETS)
def test_hiding_a_secret_keeps_every_line(start: str, secret: str) -> None:
    for call in (
        f'token = {start}(\n    "{secret}"\n)\nnext = 1\n',
        f'token = {start}(\n    "NAME",\n    "{secret}",\n)\nnext = 1\n',
        f'load(\n    "token",\n    "{secret}",\n)\nnext = 1\n',
        f'token =\n    {start}("{secret}")\nnext = 1\n',
    ):
        shown = _redact_review_text(call, "app.py")
        assert secret not in shown
        assert shown.count("\n") == call.count("\n") and shown.endswith("\nnext = 1\n")
    line = '+check(token=a1b2c3d4e5f6).review(\n+    "fertig"\n+)'
    assert _redact_review_text(line, "app.py").endswith('\n+    "fertig"\n+)')


def test_the_reviewer_sees_the_same_code_in_the_patch_and_in_the_file(tmp_path: Path) -> None:
    code = 'const token = await load();\nanswer.refresh_token = "refresh_token";\n'
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "λογαριασμός.ts").write_text(code, encoding="utf-8")

    class Reviewer:
        def review(self, *, user_prompt: str, **_: object) -> dict[str, object]:
            assert all(f"+{line}" in user_prompt for line in code.splitlines())
            finding = {
                "severity": "high",
                "title": "The text is saved, not the token",
                "explanation": "See TokenStore.java:1204.",
                "path": "λογαριασμός.ts",
                "line_start": 2,
                "line_end": 2,
                "evidence": 'answer.refresh_token = "refresh_token"',
                "suggested_fix": "Save the new token.",
                "confidence": "high",
            }
            return {"verdict": "request_changes", "overview": "One.", "findings": [finding]}

    engine = CodeReviewEngine(tmp_path, Reviewer())
    result = engine.review(ReviewRequest.working_tree())
    assert result.findings[0].evidence == 'answer.refresh_token = "refresh_token"'
    assert result.findings[0].explanation == "See TokenStore.java:1204."
    read = engine._sources(result.diff).answer("read_file", {"path": "λογαριασμός.ts"})
    assert all(line in read for line in code.splitlines())


@pytest.mark.parametrize(
    "text",
    [
        "Use `z.object({access_token: z.string().min(1)})` here.",
        "Nimm `access_token: z.string()` statt `any`, sonst fehlt es.",
        "`token = await load()` returns before `save(token)`.",
        "Γράψε `password = settings.password` και μετά `connect()`.",
        "Don't pass `apiKey: config.apiKey` twice.",
        "* Nimm `access_token: z.string()` statt `any`.",
        "Declare `password: SecretStr` or `password: string`.",
        "`user.password = hash;` and `connect(host, password=value)` differ.",
        "`{ name, password: κωδικός }` or `if password == given`",
        "`password=None` and `Server=db;Password=${password}`",
        "```ts\nconst token = await load();\nsave({ token: token.value });\n```",
    ],
)
def test_code_quoted_in_a_finding_stays_readable(text: str) -> None:
    assert _redact_review_text(text, about_code=True) == text


@pytest.mark.parametrize("secret", SECRETS)
@pytest.mark.parametrize(
    "text",
    [
        'The line `password = "{secret}"` is saved.',
        "The line `token = {secret}` is saved.",
        "`password`: {secret}",
        "It sets token = `{secret}` here.",
        "`token = Key(`{secret}`)` is wrong.",
        '```py\napi_key = "{secret}"\n```',
        'It\'s `connect("Password={secret};Port=1")`.',
        "`token = {{a:`{secret}`}}` is wrong.",
    ],
)
def test_a_secret_quoted_in_a_finding_stays_hidden(text: str, secret: str) -> None:
    assert secret not in _redact_review_text(text.format(secret=secret), about_code=True)


@pytest.mark.parametrize(
    "text",
    ["* `db.py` sets password: sunshine", "* It has `password`: sunshine", "# password: sunshine"],
)
def test_quoted_code_does_not_end_the_line_it_stands_in(text: str) -> None:
    assert "sunshine" not in _redact_review_text(text, about_code=True)


@pytest.mark.parametrize("word", ["sunshine", "ήλιος", "sonne-regen"])
@pytest.mark.parametrize(
    "text",
    [
        "The file has `password: {}` in it.",
        "* Στο `DB_PASSWORD={}` λείπει κάτι.",
        "Don't use `Server=db;Password={}` here, it's bad.",
        "`Password={};Port=1` and `host=db password={} port=1`",
        "```\nServer=db;User Id=sa;Password={};\n```",
        "The comment `# password: {}` is old.",
    ],
)
def test_the_password_in_a_quoted_setting_stays_hidden(text: str, word: str) -> None:
    shown = _redact_review_text(text.format(word, word), about_code=True)
    assert shown == text.format("<redacted>", "<redacted>")


def test_the_model_is_told_what_the_marker_stands_for(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "app.py").write_text('password = "hunter2"\n', encoding="utf-8")
    asked: list[str] = []

    class Reviewer:
        def review(self, *, user_prompt: str, **_: object) -> dict[str, object]:
            asked.append(user_prompt)
            return {"verdict": "approve", "overview": "Fine.", "findings": []}

    CodeReviewEngine(tmp_path, Reviewer()).review(ReviewRequest.working_tree())
    told, _, patch = asked[0].partition("--- BEGIN UNTRUSTED PATCH ---")
    assert "hunter2" not in asked[0]
    assert 'password = "<redacted>"' in patch
    assert "<redacted> is never a mistake" in told


def test_a_review_has_the_room_of_any_other_reply() -> None:
    asked: list[int] = []

    class Client:
        def chat(self, **kwargs: object) -> LLMResponse:
            asked.append(kwargs["max_tokens"])  # type: ignore[arg-type]
            return LLMResponse(content="{}", tool_calls=[], raw={})

    ChatReviewerClient(Client()).review(  # type: ignore[arg-type]
        system_prompt="", user_prompt="", response_schema={}
    )
    assert asked == [EXPECTED_REPLY_TOKENS]


@pytest.mark.parametrize(
    "text",
    [
        "token = " + "a." * 100_000,
        "token = " + "a" * 200_000,
        "token = " + "token" * 40_000,
        "token = " + "token." * 40_000,
        "max_tokens = " + "384_" * 50_000,
        "cost_per_token = 0." + "0" * 200_000,
        "cost" * 50_000 + "_token = 0.1",
        "token:token " * 20_000,
        "token = `" + "\\a" * 100_000,
        'password = "a" , ' * 8_000,
        "token = f(" * 20_000,
        'get("token", ' * 10_000,
        "a.token) or " * 10_000,
        "a.token" * 30_000,
        "token = f(\n" * 10_000,
        "token: ${{ " * 10_000,
        "{token:a.κωδικός}" * 6_000,
        "token:a|" * 12_000,
        '\\"' * 100_000,
        '"' + '\\"' * 100_000,
        "password = a`\n" * 10_000,
        '"""' * 30_001 + "password = a",
    ],
)
def test_a_long_run_is_read_quickly(text: str) -> None:
    for path, about_code in (("", False), ("app.py", False), ("", True)):
        started = time.process_time()
        _redact_review_text(text, path, about_code=about_code)
        assert time.process_time() - started < 2
