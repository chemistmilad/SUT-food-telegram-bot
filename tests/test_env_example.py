"""Tests for .env.example: it must stay a valid, unambiguous template."""

import re
from pathlib import Path
from urllib.parse import urlparse

from dotenv import dotenv_values
from dotenv.parser import parse_stream


ROOT = Path(__file__).resolve().parent.parent
ENV_EXAMPLE = ROOT / ".env.example"

# A well-formed template line: optional "export", a KEY, then "=".
_KEY_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def _expected_keys():
    """Return the keys declared by .env.example, failing on stray lines."""
    keys = []
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _KEY_LINE.match(line)
        assert match, f"unparsed line in .env.example: {line!r}"
        keys.append(match.group(1))
    return keys


def test_env_example_has_no_unparsed_lines():
    """Every non-comment line must parse; dotenv must see all declared keys."""
    expected = _expected_keys()

    values = dotenv_values(ENV_EXAMPLE)
    assert set(values) == set(expected)
    assert len(values) == len(expected)  # no duplicate keys

    # dotenv marks a malformed statement with error=True (1-based line).
    with ENV_EXAMPLE.open(encoding="utf-8") as handle:
        errors = [
            binding.original.line
            for binding in parse_stream(handle)
            if binding.error
        ]
    assert errors == []


def test_env_example_ntfy_url_is_a_base_url():
    """NTFY_URL must be the server base; the topic is appended separately."""
    values = dotenv_values(ENV_EXAMPLE)

    base = values["NTFY_URL"]
    parsed = urlparse(base)
    assert parsed.scheme == "https"
    assert parsed.netloc == "ntfy.sh"
    assert parsed.path in ("", "/"), f"NTFY_URL must not include a path: {base!r}"

    topic = values["NTFY_TOPIC"]
    assert topic
    assert f"{base.rstrip('/')}/{topic}" == "https://ntfy.sh/food-plan"
