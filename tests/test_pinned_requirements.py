"""Every runtime dependency is pinned, so a rebuild cannot pull in a breaking release."""

from pathlib import Path

REQUIREMENTS = Path(__file__).resolve().parents[1] / "requirements.txt"


def _entries():
    for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            yield line


def test_every_dependency_has_an_exact_version():
    loose = [
        entry
        for entry in _entries()
        if "==" not in entry or any(op in entry for op in (">", "<", "~", "!", ","))
    ]
    assert not loose, f"pin these with ==: {loose}"


def test_sentry_stays_on_the_2x_line_the_app_is_written_for():
    sentry = next(entry for entry in _entries() if entry.startswith("sentry-sdk"))
    assert sentry.split("==", 1)[1].startswith("2.")
