"""WIN-07 result checks only; never evidence of actual network or GUI execution."""
from collections import Counter
from decimal import Decimal, InvalidOperation


MODELS = ("google/gemma-4-31b-it:free", "qwen/qwen3.8-27b:free",
          "nvidia/nemotron-3-super-120b-a12b:free")
STAGES = ("stage1", "stage1_5", "stage2", "stage3")
COUNTS = dict(zip(STAGES, (3, 0, 3, 1)))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def zero(value):
    if type(value) not in (int, float, str, Decimal):
        return False
    try:
        number = Decimal(str(value))
        return number.is_finite() and number.is_zero()
    except (InvalidOperation, ValueError):
        return False


def text_present(value):
    return isinstance(value, str) and bool(value.strip())


def verify_usage(usage, chairman):
    stages = usage["by_stage"]
    require(set(stages) == set(STAGES), "unexpected usage stages")
    for stage, count in COUNTS.items():
        bucket = stages[stage]
        require(type(bucket.get("requests", 0)) is int and bucket.get("requests", 0) == count,
                "unexpected stage request count")
        if count:
            require(set(bucket["by_model"]) == (set(MODELS) if count == 3 else {chairman}),
                    "unexpected stage usage model")
            for model_bucket in bucket["by_model"].values():
                require(model_bucket.get("requests") == 1, "unexpected model request count")
                verify_cost(model_bucket)
            verify_cost(bucket)
        else:
            require(not bucket.get("by_model"), "unexpected normalization model")
    total = usage["total"]
    require(total.get("requests") == 7, "unexpected total request count")
    require(set(usage["by_model"]) == set(MODELS), "unexpected total usage model")
    for model, bucket in usage["by_model"].items():
        require(bucket.get("requests") == (3 if model == chairman else 2), "unexpected model total")
        verify_cost(bucket)
    verify_cost(total)


def verify_cost(bucket):
    require(bucket.get("cost_known") is True and bucket.get("cost_incomplete", False) is False
            and bucket.get("cost_sources") == ["provider"] and bucket.get("cost_source") == "provider"
            and bucket.get("cost_unattributed", False) is False, "provider cost provenance missing")
    require(all(zero(bucket.get(key)) for key in ("cost_usd", "cost_observed_usd", "cost_estimated_usd")),
            "nonzero or unknown cost")
    require(type(bucket.get("total_tokens")) is int and bucket["total_tokens"] > 0,
            "missing positive token usage")


def verify_round(events, rest, disk, question):
    """First fresh Free round: require normal success, not degraded/cached results."""
    expected = [(stage, state) for stage in STAGES for state in ("started", "completed")]
    require([event["type"] for event in events] == ["engine_progress"] * 8 +
            ["stage1_complete", "stage2_complete", "stage3_complete", "complete"],
            "unexpected SSE event sequence")
    progress = [event["data"] for event in events[:8]]
    require([(event["stage"], event["state"]) for event in progress] == expected,
            "invalid stage progress")
    metadata = events[-1]["metadata"]
    require(metadata == events[-2]["metadata"] == events[-3]["metadata"]
            and metadata.get("ui_runtime_progress") == progress, "metadata mismatch")
    require(metadata.get("status") not in ("failed", "partial") and not metadata.get("degraded_mode"),
            "partial or failed round")
    answers, reviews, final = (event["data"] for event in events[8:11])
    require(Counter(row["model"] for row in answers) == Counter(MODELS)
            and all(text_present(row.get("response")) and not row.get("error_status") for row in answers),
            "incomplete individual responses")
    labels = metadata["label_to_model"]
    require(set(labels) == {"Response A", "Response B", "Response C"}
            and all(isinstance(entry, dict) and isinstance(entry.get("model"), str)
                    and type(entry.get("display_index")) is int
                    and entry["display_index"] == index
                    for index, (_, entry) in enumerate(sorted(labels.items())))
            and {entry["model"] for entry in labels.values()} == set(MODELS), "invalid label mapping")
    require(Counter(row["model"] for row in reviews) == Counter(MODELS), "incomplete reviews")
    for row in reviews:
        ballot = row["parsed_ranking"]
        require(text_present(row.get("ranking")) and not ballot.get("abstained")
                and Counter(ballot.get("ranking", [])) == Counter(labels.keys()), "invalid peer ballot")
    peer = metadata["peer_review"]
    require(peer.get("state") == "completed" and peer.get("valid_reviews") == 3
            and peer.get("effective_votes") == 6 and peer.get("ranked_candidates") == 3,
            "incomplete peer validation")
    rankings = metadata["aggregate_rankings"]
    require(Counter(row["model"] for row in rankings) == Counter(MODELS)
            and all(row.get("vote_count") == 2 for row in rankings), "invalid aggregate votes")
    chairman = final.get("model")
    require(chairman == MODELS[0] and text_present(final.get("response")) and not final.get("error_status"),
            "invalid chairman synthesis")
    config = metadata["config"]
    require(config.get("council_size") == config.get("responses_received") == 3
            and config.get("chairman") == chairman and config.get("exclude_self_votes") is True,
            "invalid effective council")
    verify_usage(metadata["usage"], chairman)
    messages = [{"role": "user", "content": question}, {"role": "assistant", "stage1": answers,
                "stage2": reviews, "stage3": final, "metadata": metadata}]
    require(rest == disk and rest.get("messages") == messages
            and rest.get("title") == " ".join(question.split())[:50].strip(), "persisted result mismatch")
