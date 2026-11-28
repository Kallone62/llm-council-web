"""Normalize PowerShell's diagnostic display, not the underlying error text."""
import re


def diagnostic_text(output):
    plain = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    # ConciseView wraps long diagnostics into continuation lines with a gutter.
    lines = [re.sub(r"^\s*\|\s*", "", line) for line in plain.splitlines()
             if not re.match(r"^\s*\d+\s*\|", line)]
    return " ".join(" ".join(lines).split())
