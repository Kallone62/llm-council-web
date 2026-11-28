"""Independent byte-level WIN-03 preservation and candidate identity oracle."""
import hashlib
from pathlib import Path


class AcceptanceFailure(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise AcceptanceFailure(message)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def manifest(root):
    root = Path(root)
    return {p.relative_to(root).as_posix(): digest(p)
            for p in root.rglob("*") if p.is_file()}


def user_state(root):
    root = Path(root)
    state = {}
    for name in (".env", "llm_council.yaml"):
        path = root / name
        if path.is_file():
            state[name] = digest(path)
    state["data"] = manifest(root / "data")
    return state


def payload_manifest(root):
    return {name: value for name, value in manifest(root).items()
            if name not in {".env", "llm_council.yaml"}
            and not name.startswith("data/")}


def assert_preserved(target, expected):
    actual = user_state(target)
    require(actual.get(".env") == expected[".env"], "API key file not preserved")
    require(actual.get("llm_council.yaml") == expected["llm_council.yaml"],
            "user YAML not preserved")
    require(actual["data"] == expected["data"], "conversation data not preserved")


def assert_payload(target, expected):
    actual = payload_manifest(target)
    require(actual == expected, "candidate application payload mismatch")


def assert_config_path(reported, expected):
    """Compare actual file identity, including Windows short/long path aliases."""
    actual = Path(reported)
    expected = Path(expected)
    try:
        matches = actual.is_absolute() and expected.is_absolute() and actual.samefile(expected)
    except OSError:
        matches = False
    require(matches, f"running engine uses wrong config path: reported={str(actual)!r}; "
                     f"expected={str(expected)!r}")
