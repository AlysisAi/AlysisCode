"""What GitHub's own keys look like, for everything that hides them.

The app keys that GitHub gives out since 2026 are ``ghs_<app>_<JWT>``: about 520 signs with "_",
"-" and "." in them. The older ones are a prefix and letters and digits. A key that was cut short
somewhere is still taken as far as it goes, and a full stop behind one belongs to the sentence.

No look at the sign before it is part of this, because what may stand there differs by text.
"""

GITHUB_TOKEN = (
    r"(?:gh[pousr]_(?:"
    # A JWT is Base64 of '{"…', so it begins with "eyJ". Names with "_" in them don't.
    r"[A-Za-z0-9]{1,40}_eyJ[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]+){0,2}"
    r"|[A-Za-z0-9]{20,}"
    r")|github_pat_[A-Za-z0-9_]{20,})"
)
