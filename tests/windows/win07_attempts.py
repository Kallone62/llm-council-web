"""WIN-07 acceptance of the installed process's opt-in HTTP transport journal."""
from collections import Counter

from win07_oracle import MODELS, require

CATALOG = "https://openrouter.ai/api/v1/models"
COMPLETIONS = "https://openrouter.ai/api/v1/chat/completions"


def verify_attempts(rows, listener_pid):
    require(type(listener_pid) is int and listener_pid > 0 and isinstance(rows, list) and rows
            and rows[0] == {"event": "startup", "pid": listener_pid}, "wrong audit process identity")
    attempts, finished = {}, set()
    for row in rows[1:]:
        event, ident = row.get("event"), row.get("id")
        require(event in ("attempt", "response"), "blocked, failed or unexpected transport event")
        require(type(ident) is int and ident > 0, "invalid transport identity")
        if event == "response":
            require(set(row) == {"event", "id", "status"} and ident in attempts and ident not in finished,
                    "unmatched transport response")
            require(type(row["status"]) is int and row["status"] == 200, "non-success transport response")
            finished.add(ident)
            continue
        require(set(row) == {"event", "id", "auth_verified", "kind", "model", "method", "url"}
                and ident == len(attempts) + 1 and row["auth_verified"] is True,
                "invalid transport attempt")
        expected_route = ("catalog", None, "GET", CATALOG) if ident == 1 else (
            "completion", row["model"], "POST", COMPLETIONS)
        require(tuple(row[key] for key in ("kind", "model", "method", "url")) == expected_route
                and (ident == 1 or row["model"] in MODELS), "unexpected transport route")
        if ident in (2, 5, 8):
            require(finished == set(range(1, ident)), "transport stage order mismatch")
        attempts[ident] = row
    require(len(attempts) == 8 and finished == set(attempts), "incomplete or extra transport attempts")
    for start in (2, 5):
        require(Counter(attempts[i]["model"] for i in range(start, start + 3)) == Counter(MODELS),
                "wrong transport model distribution")
    require(attempts[8]["model"] == MODELS[0], "wrong transport Chairman")


def verify_startup(rows, listener_pid):
    """A keyless process must have exactly its startup marker, no attempts."""
    require(type(listener_pid) is int and listener_pid > 0 and
            rows == [{"event": "startup", "pid": listener_pid}],
            "invalid or nonempty keyless audit journal")
