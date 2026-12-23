from uuid import uuid4

import pytest
from sqlalchemy import select

from app import inference
from app.active_learning import uncertainty
from app.db import session_scope
from app.models import (
    DatasetItem,
    Job,
    ModelSpec,
    Reference,
    Work,
    LearningSample,
    Revision,
)
from app.tasks import execute_job
from test_workflow import save

API = "/api/v1"


def test_strategies_and_invalid_probabilities():
    labels = {"a", "b", "c"}
    signals = {"score": 0.5, "probabilities": {"a": 0.5, "b": 0.5, "c": 0}}
    assert uncertainty("entropy", {}, signals, labels)[0] == 1
    assert uncertainty("margin", {}, signals, labels)[0] == 1
    assert uncertainty("least_confidence", {}, signals, labels)[0] == 0.5
    assert uncertainty("least_confidence", {"boxes": []}, {}, labels)[0] == 1
    assert (
        uncertainty(
            "least_confidence", {"boxes": [{}, {}]}, {"box_scores": [0.9, 0.2]}, labels
        )[0]
        == 0.8
    )
    for invalid in (None, True, float("nan"), float("inf"), -1, 1.1):
        with pytest.raises(ValueError):
            uncertainty("least_confidence", {}, {"score": invalid}, labels)
    for dist in (None, {"a": 1}, {"a": 0.2, "b": 0.2, "c": 0.2}):
        with pytest.raises(ValueError):
            uncertainty("entropy", {}, {"probabilities": dist}, labels)


def test_image_empty_detection_is_a_suggestion_only(client, workspace, monkeypatch):
    from test_workflow import image_bytes

    p, s, _, h = workspace("image_detection")
    path = f"{API}/projects/{p['id']}"
    upload = client.post(
        path + "/imports",
        headers={**h, "Idempotency-Key": str(uuid4())},
        files={"file": ("photo.png", image_bytes())},
    ).json()
    execute_job.run(upload["id"])
    with session_scope() as db:
        dataset_id = db.get(Job, upload["id"]).result["dataset_id"]
        model = ModelSpec(
            name="detector", adapter="yolo", task_type="image_detection", config={}
        )
        db.add(model)
    exp = experiment(client, path, {"id": dataset_id}, h)
    assert (
        enqueue(
            client, exp + "/rounds", h, {"strategy": "margin", "model_id": model.id}
        ).status_code
        == 400
    )
    monkeypatch.setattr(
        inference,
        "predict",
        lambda *args: (
            {
                "task_type": "image_detection",
                "coordinate_space": "original_image_pixels",
                "boxes": [],
                "explicit_empty": True,
            },
            {"box_scores": []},
        ),
    )
    job = enqueue(
        client,
        exp + "/rounds",
        h,
        {"strategy": "least_confidence", "model_id": model.id},
    ).json()
    execute_job.run(job["id"])
    rid = client.get(exp, headers=h).json()["rounds"][0]["id"]
    sample = client.get(API + "/active-rounds/" + rid + "/samples", headers=h).json()[0]
    assert (
        sample["state"] == "unstarted"
        and sample["score"] == 1
        and sample["prediction_id"]
    )
    assert "漏检" in sample["reason"]


def setup_pool(client, workspace, accounts):
    p, s, d, h = workspace()
    path = f"{API}/projects/{p['id']}"
    client.post(
        path + "/members",
        headers=h,
        params={"user_id": accounts["ids"]["reviewer"], "role": "reviewer"},
    ).raise_for_status()
    items = [
        client.post(
            path + "/texts", headers=h, json={"dataset_id": d["id"], "text": f"文本{i}"}
        ).json()
        for i in range(6)
    ]
    client.post(f"{API}/datasets/{d['id']}/publish", headers=h).raise_for_status()
    with session_scope() as db:
        for i, split in ((4, "val"), (5, "test")):
            db.get(DatasetItem, (d["id"], items[i]["id"])).split = split
            db.add(
                Reference(
                    item_id=items[i]["id"],
                    schema_id=s["id"],
                    content={"label_id": s["labels"][0]["id"]},
                )
            )
        model = ModelSpec(
            name="test", adapter="bert", task_type="text_classification", config={}
        )
        db.add(model)
    return path, s, d, h, items, model.id


def accept(client, item, s, h, accounts, rid=None):
    result = save(client, item, s, h)[0].json()
    revision = result["revision"]["id"]
    body = {
        "schema_id": s["id"],
        "revision_id": revision,
        "expected_version": result["work"]["version"],
        "round_id": rid,
        "active_seconds": 9,
    }
    url = f"{API}/items/{item['id']}/submit"
    submitted = client.post(url, json=body, headers=h)
    assert submitted.status_code == 200, submitted.text
    assert client.post(url, json=body, headers=h).status_code == 200
    client.post(
        f"{API}/revisions/{revision}/reviews",
        headers=accounts["headers"]["reviewer"],
        json={
            "decision": "accept",
            "expected_version": submitted.json()["version"],
            "operation_id": str(uuid4()),
        },
    ).raise_for_status()


def experiment(client, path, d, h, budget=3):
    res = client.post(
        path + "/active-learning",
        headers=h,
        json={"name": "学习", "dataset_id": d["id"], "batch_size": 2, "budget": budget},
    )
    assert res.status_code == 201, res.text
    return API + "/active-learning/" + res.json()["id"]


def enqueue(client, url, h, body, key=None):
    return client.post(
        url, headers={**h, "Idempotency-Key": key or str(uuid4())}, json=body
    )


def test_round_lifecycle_feedback_cumulative_training_and_isolated_eval(
    client, workspace, accounts, monkeypatch
):
    path, s, d, h, items, model = setup_pool(client, workspace, accounts)
    accept(client, items[4], s, h, accounts)
    val = client.get(
        path + "/items", headers=h, params={"dataset_id": d["id"], "split": "val"}
    ).json()
    assert [row["id"] for row in val] == [items[4]["id"]]
    assert client.get(path + "/items?split=val", headers=h).status_code == 400
    exp = experiment(client, path, d, h)
    labels = [x["id"] for x in s["labels"]]
    seen = []

    def predict(db, model, job, project, schema, item):
        seen.append(item.text)
        score = [0.99, 0.51, 0.65, 0.96, 0.92, 0.99][int(item.text[-1])]
        return {"task_type": "text_classification", "label_id": labels[0]}, {
            "score": score,
            "probabilities": dict(zip(labels, [score, 1 - score])),
        }

    monkeypatch.setattr(inference, "predict", predict)
    spec = {"strategy": "entropy", "model_id": model}
    url = exp + "/rounds"
    job = enqueue(client, url, h, spec, "same-operation").json()
    assert enqueue(client, url, h, spec, "same-operation").json()["id"] == job["id"]
    assert (
        enqueue(client, url, h, {"strategy": "random"}, "same-operation").status_code
        == 409
    )
    assert enqueue(client, url, h, spec).status_code == 409
    execute_job.run(job["id"])
    detail = client.get(exp, headers=h).json()
    assert detail["used"] == 2, detail
    assert sorted(seen) == ["文本0", "文本1", "文本2", "文本3"]
    rid = detail["rounds"][0]["id"]
    batch = f"{API}/active-rounds/{rid}"
    samples = client.get(batch + "/samples", headers=h).json()
    assert [x["item_id"] for x in samples] == [items[1]["id"], items[2]["id"]]
    assert all(x["prediction_id"] and x["state"] == "unstarted" for x in samples)
    assert enqueue(client, url, h, spec).status_code == 409
    for item in items[1:3]:
        claimed = client.post(
            path + "/claims/next", headers=h, params={"round_id": rid}
        )
        assert claimed.json()["item_id"] == item["id"]
        accept(client, item, s, h, accounts, rid)
    assert (
        client.post(path + "/claims/next", headers=h, params={"round_id": rid}).json()[
            "item_id"
        ]
        is None
    )
    first = client.get(exp, headers=h).json()["rounds"][0]
    assert first["accepted"] == first["matched"] == 2 and first["active_seconds"] == 18
    train = enqueue(
        client, batch + "/train", h, {"config": {"checkpoint": "bert-base"}}
    ).json()
    with session_scope() as db:
        snapshot = db.get(Job, train["id"]).config["snapshot"]
        assert {(r["item_id"], r["split"]) for r in snapshot} == {
            (items[i]["id"], split)
            for i, split in [(1, "train"), (2, "train"), (4, "val")]
        }
    seen.clear()
    evaluation = enqueue(
        client, batch + "/evaluate", h, {"model_id": model, "split": "test"}
    ).json()
    execute_job.run(evaluation["id"])
    assert seen == ["文本5"]
    assert (
        client.get(exp, headers=h).json()["rounds"][0]["evaluation_job"]["result"][
            "count"
        ]
        == 1
    )
    last = enqueue(client, url, h, {"strategy": "random"}).json()
    execute_job.run(last["id"])
    detail = client.get(exp, headers=h).json()
    assert detail["used"] == 3 and detail["rounds"][0]["selected"] == 1
    assert enqueue(client, url, h, spec).status_code == 409


def test_failure_cancellation_permissions_and_closed_round(
    client, workspace, accounts, monkeypatch
):
    path, s, d, h, items, model = setup_pool(client, workspace, accounts)
    exp = experiment(client, path, d, h)
    assert client.get(exp, headers=accounts["headers"]["outsider"]).status_code == 404
    spec = {"strategy": "random"}
    assert (
        enqueue(
            client, exp + "/rounds", accounts["headers"]["reviewer"], spec
        ).status_code
        == 403
    )
    job = enqueue(client, exp + "/rounds", h, spec).json()
    client.post(f"{API}/jobs/{job['id']}/cancel", headers=h).raise_for_status()
    execute_job.run(job["id"])
    monkeypatch.setattr(inference, "predict", lambda *args: ({}, {"score": 0.6}))
    bad = enqueue(
        client, exp + "/rounds", h, {"strategy": "entropy", "model_id": model}
    ).json()
    execute_job.run(bad["id"])
    result = client.get(exp, headers=h).json()
    assert result["used"] == 0 and result["rounds"][0]["job"]["status"] == "failed"
    assert enqueue(client, f"{API}/jobs/{bad['id']}/retry", h, {}).status_code == 409
    good = enqueue(client, exp + "/rounds", h, spec).json()
    execute_job.run(good["id"])
    detail = client.get(exp, headers=h).json()
    rid = detail["rounds"][0]["id"]
    assert detail["used"] == 2
    other = experiment(client, path, d, h)
    job = enqueue(client, other + "/rounds", h, spec).json()
    execute_job.run(job["id"])
    with session_scope() as db:
        assert len(set(db.scalars(select(LearningSample.item_id)))) == 4
        assert not db.scalar(select(Revision))
        assert all(w.state == "unstarted" for w in db.scalars(select(Work)))
    client.post(exp + "/close", headers=h).raise_for_status()
    assert enqueue(client, exp + "/rounds", h, spec).status_code == 409
    assert (
        client.post(
            path + "/claims/next", headers=h, params={"round_id": rid}
        ).status_code
        == 409
    )


def test_random_repeatable_and_claim_skips_busy_items(client, workspace, accounts):
    path, s, d, h, items, model = setup_pool(client, workspace, accounts)

    def choose():
        exp = experiment(client, path, d, h)
        job = enqueue(client, exp + "/rounds", h, {"strategy": "random"}).json()
        execute_job.run(job["id"])
        rid = client.get(exp, headers=h).json()["rounds"][0]["id"]
        return (
            exp,
            rid,
            [
                r["item_id"]
                for r in client.get(
                    API + "/active-rounds/" + rid + "/samples", headers=h
                ).json()
            ],
        )

    exp, rid, ids = choose()
    client.post(exp + "/close", headers=h).raise_for_status()
    exp, rid, repeated = choose()
    assert ids == repeated and len(ids) == 2
    for auth, expected in [(h, ids[0]), (accounts["admin"], ids[1])]:
        r = client.post(path + "/claims/next", headers=auth, params={"round_id": rid})
        assert r.json()["item_id"] == expected
    foreign, _, _, _ = workspace()
    assert (
        client.post(
            API + "/projects/" + foreign["id"] + "/claims/next",
            headers=h,
            params={"round_id": rid},
        ).status_code
        == 404
    )
    new_schema = client.post(
        path + "/schemas", headers=h, json={"labels": [{"name": "C"}]}
    ).json()
    client.post(
        API + "/schemas/" + new_schema["id"] + "/publish", headers=h
    ).raise_for_status()
    assert (
        client.post(
            path + "/claims/next", headers=h, params={"round_id": rid}
        ).status_code
        == 409
    )
    assert (
        enqueue(client, exp + "/rounds", h, {"strategy": "random"}).status_code == 409
    )
