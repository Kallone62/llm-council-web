"""Synthetic oracle controls, not live Windows acceptance."""
import copy
import pytest
from win07_oracle import MODELS, STAGES, COUNTS, verify_round


def fixture():
    def bucket(n):
        return {"requests": n, "total_tokens": 10*n, "cost_known": True,
                "cost_source": "provider", "cost_sources": ["provider"], "cost_usd": 0,
                "cost_observed_usd": 0, "cost_estimated_usd": 0}
    stages = {s: {**bucket(n), "by_model": {m: bucket(1) for m in
              (MODELS if n == 3 else MODELS[:1] if n else ())}} for s, n in COUNTS.items()}
    progress = [{"stage": s, "state": state, "elapsed_seconds": i} for i, (s, state) in enumerate(
                (s, state) for s in STAGES for state in ("started", "completed"))]
    labels = {f"Response {chr(65+i)}": {"model": m, "display_index": i} for i, m in enumerate(MODELS)}
    meta = {"ui_runtime_progress": progress, "label_to_model": labels,
            "peer_review": {"state": "completed", "valid_reviews": 3, "effective_votes": 6, "ranked_candidates": 3},
            "aggregate_rankings": [{"model": m, "vote_count": 2} for m in MODELS],
            "config": {"council_size": 3, "responses_received": 3, "chairman": MODELS[0], "exclude_self_votes": True},
            "usage": {"by_stage": stages, "total": bucket(7), "by_model": {m: bucket(3 if m == MODELS[0] else 2) for m in MODELS}}}
    answers = [{"model": m, "response": "answer"} for m in MODELS]
    reviews = [{"model": m, "ranking": "review", "parsed_ranking": {"ranking": list(labels)}} for m in MODELS]
    final = {"model": MODELS[0], "response": "final"}
    events = [{"type": "engine_progress", "data": p} for p in progress] + [
        {"type": "stage1_complete", "data": answers}, {"type": "stage2_complete", "data": reviews, "metadata": meta},
        {"type": "stage3_complete", "data": final, "metadata": meta}, {"type": "complete", "metadata": meta}]
    record = {"title": "Question", "messages": [{"role": "user", "content": "Question"},
              {"role": "assistant", "stage1": answers, "stage2": reviews, "stage3": final, "metadata": meta}]}
    return events, record, copy.deepcopy(record), "Question"


def test_normal():
    verify_round(*fixture())


@pytest.mark.parametrize("mutation,expected", [
    (lambda e,r,d: e.pop(), "unexpected SSE event sequence"),
    (lambda e,r,d: e[0]["data"].update(state="failed"), "invalid stage progress"),
    (lambda e,r,d: e[-1].update(metadata={}), "metadata mismatch"),
    (lambda e,r,d: e[-1]["metadata"].update(status="partial"), "partial or failed round"),
    (lambda e,r,d: e[8]["data"].pop(), "incomplete individual responses"),
    (lambda e,r,d: e[8]["data"][0].update(response=" "), "incomplete individual responses"),
    (lambda e,r,d: e[-1]["metadata"]["label_to_model"]["Response A"].update(display_index=2), "invalid label mapping"),
    (lambda e,r,d: e[-1]["metadata"]["label_to_model"]["Response A"].update(model=MODELS[1]), "invalid label mapping"),
    (lambda e,r,d: e[9]["data"][0]["parsed_ranking"]["ranking"].pop(), "invalid peer ballot"),
    (lambda e,r,d: e[-1]["metadata"]["peer_review"].update(effective_votes=5), "incomplete peer validation"),
    (lambda e,r,d: e[-1]["metadata"]["aggregate_rankings"][0].update(vote_count=3), "invalid aggregate votes"),
    (lambda e,r,d: e[10]["data"].update(response=""), "invalid chairman synthesis"),
    (lambda e,r,d: e[10]["data"].update(model="paid/model"), "invalid chairman synthesis"),
    (lambda e,r,d: e[-1]["metadata"]["usage"]["total"].update(cost_source="registry_estimate"), "provider cost provenance missing"),
    (lambda e,r,d: e[-1]["metadata"]["usage"]["total"].update(cost_incomplete=True), "provider cost provenance missing"),
    (lambda e,r,d: e[-1]["metadata"]["usage"]["total"].update(cost_usd=.01), "nonzero or unknown cost"),
    (lambda e,r,d: e[-1]["metadata"]["usage"]["total"].update(cost_observed_usd=False), "nonzero or unknown cost"),
    (lambda e,r,d: e[-1]["metadata"]["usage"]["total"].update(total_tokens=0), "missing positive token usage"),
    (lambda e,r,d: e[-1]["metadata"]["usage"]["by_stage"]["stage1_5"].update(requests=1), "unexpected stage request count"),
    (lambda e,r,d: d.update(title="lost"), "persisted result mismatch"),
])
def test_reject(mutation, expected):
    e, r, d, q = fixture()
    mutation(e,r,d)
    with pytest.raises(ValueError, match=expected):
        verify_round(e,r,d,q)
