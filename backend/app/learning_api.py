"""Project-scoped active learning experiments and round jobs."""

from typing import Literal
from fastapi import APIRouter, Depends, Header, Query
from pydantic import Field
from sqlalchemy import select, func

from .active_learning import candidate_query, check_open, sampling_model, used_budget
from .api import row
from .db import get_db
from .inference import ensure_model_available
from .models import (
    AnnotationFeedback,
    Dataset,
    DatasetItem,
    Item,
    Job,
    LearningExperiment as Experiment,
    LearningRound as Round,
    LearningSample as Sample,
    ModelSpec,
    Reference,
    Work,
)
from .schemas import Input
from .security import current_user, project_access, fail, record
from .tasks import create_job
from .training import validate_training_config

router = APIRouter(prefix="/api/v1", tags=["主动学习"])
key_header = Header(alias="Idempotency-Key", min_length=8, max_length=100)
pending = {"queued", "running", "cancel_requested"}


class ExperimentInput(Input):
    name: str = Field(min_length=1, max_length=100)
    dataset_id: str
    budget: int = Field(ge=1, le=1000000)
    batch_size: int = Field(ge=1, le=1000)
    seed: int = Field(default=42, ge=0, le=2147483647)


class Selection(Input):
    strategy: Literal["random", "least_confidence", "entropy", "margin"]
    model_id: str | None = None


class Train(Input):
    config: dict


class Evaluate(Input):
    model_id: str
    split: Literal["val", "test"] = "val"


def access(db, user, exp_id, write=False):
    query = select(Experiment).where(Experiment.id == exp_id)
    exp = db.scalar(query.with_for_update() if write else query)
    if not exp:
        fail("NOT_FOUND", "实验不存在。", 404)
    project = project_access(
        db, user, exp.project_id, ("owner",) if write else None, write
    )
    return exp, project


def summary(exp):
    return {
        **row(exp, ("initial_snapshot",)),
        "initial_count": sum(x["split"] == "train" for x in exp.initial_snapshot),
        "validation_count": sum(x["split"] == "val" for x in exp.initial_snapshot),
    }


def job_status(job):
    if not job:
        return None
    return {
        "id": job.id,
        "status": job.status,
        "errors": job.errors,
        "result": job.result,
        "split": job.config.get("split"),
        "model_id": job.config.get("model_id"),
    }


@router.post("/projects/{project_id}/active-learning", status_code=201)
def create(
    project_id: str,
    body: ExperimentInput,
    user=Depends(current_user),
    db=Depends(get_db),
):
    project = project_access(db, user, project_id, ("owner",), True)
    dataset = db.get(Dataset, body.dataset_id)
    if (
        not dataset
        or dataset.project_id != project.id
        or dataset.status != "ready"
        or not project.active_schema_id
        or not body.name.strip()
    ):
        fail("INVALID_EXPERIMENT", "请填写实验名称，并选择已发布的数据版本和规范。")
    initial = [
        {"item_id": item_id, "revision_id": revision_id, "split": split}
        for item_id, revision_id, split in db.execute(
            select(Work.item_id, Work.accepted_id, DatasetItem.split)
            .join(DatasetItem, DatasetItem.item_id == Work.item_id)
            .where(
                DatasetItem.dataset_id == dataset.id,
                DatasetItem.split.in_(["train", "val"]),
                Work.schema_id == project.active_schema_id,
                Work.state == "accepted",
            )
            .order_by(Work.item_id)
        )
    ]
    exp = Experiment(
        project_id=project_id,
        schema_id=project.active_schema_id,
        initial_snapshot=initial,
        **body.model_dump(),
    )
    db.add(exp)
    db.flush()
    record(db, "learning.created", user.id, project_id, {"experiment_id": exp.id})
    db.commit()
    return summary(exp)


@router.get("/projects/{project_id}/active-learning")
def experiments(project_id: str, user=Depends(current_user), db=Depends(get_db)):
    project_access(db, user, project_id)
    return [
        summary(exp)
        for exp in db.scalars(
            select(Experiment)
            .where(Experiment.project_id == project_id)
            .order_by(Experiment.created_at.desc())
        )
    ]


@router.get("/active-learning/{exp_id}")
def detail(exp_id: str, user=Depends(current_user), db=Depends(get_db)):
    exp, project = access(db, user, exp_id)
    rounds = db.scalars(
        select(Round).where(Round.experiment_id == exp_id).order_by(Round.number.desc())
    ).all()
    results = {}
    ids = set()
    for batch in rounds:
        results[batch.id] = {
            **row(batch),
            "selected": 0,
            "accepted": 0,
            "active_seconds": 0,
            "matched": 0,
            "changed": 0,
            "unassisted": 0,
        }
        ids.update([batch.job_id, batch.training_job_id, batch.evaluation_job_id])
    jobs = {
        j.id: job_status(j)
        for j in db.scalars(select(Job).where(Job.id.in_(ids - {None})))
    }
    for entry in results.values():
        for key in ("job", "training_job", "evaluation_job"):
            entry[key] = jobs.get(entry[key + "_id"])
    for rid, state, count in db.execute(
        select(Sample.round_id, Work.state, func.count())
        .join(Work, Work.item_id == Sample.item_id)
        .where(Sample.round_id.in_(list(results)), Work.schema_id == exp.schema_id)
        .group_by(Sample.round_id, Work.state)
    ):
        results[rid]["selected"] += count
        if state == "accepted":
            results[rid]["accepted"] = count
    for rid, outcome, count, seconds in db.execute(
        select(
            AnnotationFeedback.round_id,
            AnnotationFeedback.outcome,
            func.count(),
            func.sum(AnnotationFeedback.active_seconds),
        )
        .where(AnnotationFeedback.round_id.in_(list(results)))
        .group_by(AnnotationFeedback.round_id, AnnotationFeedback.outcome)
    ):
        results[rid][outcome] = count
        results[rid]["active_seconds"] += seconds
    return {
        **summary(exp),
        "used": sum(x["selected"] for x in results.values()),
        "rounds": list(results.values()),
        "current_schema": project.active_schema_id == exp.schema_id,
    }


@router.get("/active-rounds/{round_id}/samples")
def samples(
    round_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    user=Depends(current_user),
    db=Depends(get_db),
):
    batch = db.get(Round, round_id)
    if not batch:
        fail("NOT_FOUND", "轮次不存在。", 404)
    exp, _ = access(db, user, batch.experiment_id)
    return [
        {**row(sample), "state": state, "preview": text or external or sample.item_id}
        for sample, state, text, external in db.execute(
            select(Sample, Work.state, func.substr(Item.text, 1, 100), Item.external_id)
            .join(Work, Work.item_id == Sample.item_id)
            .join(Item, Item.id == Sample.item_id)
            .where(Sample.round_id == round_id, Work.schema_id == exp.schema_id)
            .order_by(Sample.rank)
            .offset(offset)
            .limit(limit)
        )
    ]


@router.post("/active-learning/{exp_id}/close")
def close(exp_id: str, user=Depends(current_user), db=Depends(get_db)):
    exp, _ = access(db, user, exp_id, True)
    exp.closed = True
    record(db, "learning.closed", user.id, exp.project_id, {"experiment_id": exp.id})
    db.commit()
    return summary(exp)


def replay(db, user, key, kind, project_id, request):
    old = db.scalar(
        select(Job).where(Job.actor_id == user.id, Job.idempotency_key == key)
    )
    if old and (
        old.type != kind
        or old.project_id != project_id
        or old.config.get("learning_request") != request
    ):
        fail("IDEMPOTENCY_CONFLICT", "幂等键对应不同任务。", 409)
    return old


def selected_work(exp, number):
    return (
        select(Work)
        .join(Sample, Sample.item_id == Work.item_id)
        .join(Round, Round.id == Sample.round_id)
        .where(
            Round.experiment_id == exp.id,
            Round.number <= number,
            Work.schema_id == exp.schema_id,
        )
    )


@router.post("/active-learning/{exp_id}/rounds", status_code=202)
def start(
    exp_id: str,
    body: Selection,
    key: str = key_header,
    user=Depends(current_user),
    db=Depends(get_db),
):
    exp, project = access(db, user, exp_id, True)
    request = {"experiment_id": exp.id, **body.model_dump()}
    old = replay(db, user, key, "active_sampling", project.id, request)
    if old:
        return job_status(old)
    check_open(exp, project)
    last = db.scalar(
        select(Round)
        .where(Round.experiment_id == exp.id)
        .order_by(Round.number.desc())
        .limit(1)
    )
    if last and (
        db.get(Job, last.job_id).status in pending
        or db.scalar(
            selected_work(exp, last.number).where(Work.state != "accepted").limit(1)
        )
    ):
        fail("ROUND_PENDING", "请等待采样任务结束并审核全部入选样本。", 409)
    if used_budget(db, exp) >= exp.budget:
        fail("BUDGET_EXHAUSTED", "实验选样预算已用完。", 409)
    sampling_model(db, project, body.strategy, body.model_id)
    if not db.scalar(candidate_query(exp).limit(1)):
        fail("EMPTY_POOL", "没有可用的未标注训练样本。", 409)
    job = create_job(
        db, user, project.id, "active_sampling", {"learning_request": request}, key
    )
    batch = Round(
        experiment_id=exp.id,
        number=last.number + 1 if last else 1,
        job_id=job.id,
        **body.model_dump(),
    )
    db.add(batch)
    db.commit()
    return job_status(job)


def round_job(db, user, key, round_id, body, kind):
    batch = db.get(Round, round_id)
    if not batch:
        fail("NOT_FOUND", "轮次不存在。", 404)
    exp, project = access(db, user, batch.experiment_id, True)
    db.refresh(batch)
    request = {"round_id": round_id, **body.model_dump()}
    old = replay(db, user, key, kind, project.id, request)
    if old:
        return job_status(old)
    check_open(exp, project)
    if db.get(Job, batch.job_id).status != "succeeded" or db.scalar(
        selected_work(exp, batch.number).where(Work.state != "accepted").limit(1)
    ):
        fail("ROUND_PENDING", "请先完成本轮及此前入选样本的审核。", 409)
    previous = getattr(batch, kind + "_job_id")
    if previous and db.get(Job, previous).status in pending:
        fail("JOB_PENDING", "本轮已有同类任务运行中。", 409)
    config = {
        "dataset_id": exp.dataset_id,
        "schema_id": exp.schema_id,
        "active_round_id": round_id,
        "learning_request": request,
        **body.model_dump(),
    }
    if kind == "training":
        try:
            validate_training_config(body.config)
        except ValueError as e:
            fail("INVALID_TRAINING_CONFIG", str(e))
        if not any(x["split"] == "val" for x in exp.initial_snapshot):
            fail(
                "MISSING_VALIDATION",
                "实验初始快照缺少已审核的 val 样本，请准备验证数据后创建新实验。",
            )
        config["snapshot"] = exp.initial_snapshot + [
            {"item_id": w.item_id, "revision_id": w.accepted_id, "split": "train"}
            for w in db.scalars(selected_work(exp, batch.number).order_by(Work.item_id))
        ]
        config["recipe"] = (
            "bert" if project.task_type == "text_classification" else "yolo"
        )
    else:
        model = db.get(ModelSpec, body.model_id)
        if not model:
            fail("INVALID_MODEL", "模型不存在。")
        ensure_model_available(db, model, project)
        config["item_ids"] = db.scalars(
            select(DatasetItem.item_id)
            .join(Reference, Reference.item_id == DatasetItem.item_id)
            .where(
                DatasetItem.dataset_id == exp.dataset_id,
                DatasetItem.split == body.split,
                Reference.schema_id == exp.schema_id,
            )
            .order_by(DatasetItem.item_id)
        ).all()
        if not config["item_ids"]:
            fail("MISSING_REFERENCE", "所选划分没有隔离参考答案，请检查数据版本。")
    job = create_job(db, user, project.id, kind, config, key)
    setattr(batch, kind + "_job_id", job.id)
    db.commit()
    return job_status(job)


@router.post("/active-rounds/{round_id}/train", status_code=202)
def train(
    round_id: str,
    body: Train,
    key: str = key_header,
    user=Depends(current_user),
    db=Depends(get_db),
):
    return round_job(db, user, key, round_id, body, "training")


@router.post("/active-rounds/{round_id}/evaluate", status_code=202)
def evaluate(
    round_id: str,
    body: Evaluate,
    key: str = key_header,
    user=Depends(current_user),
    db=Depends(get_db),
):
    return round_job(db, user, key, round_id, body, "evaluation")
