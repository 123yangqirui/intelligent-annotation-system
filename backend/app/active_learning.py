"""Pool-based sampling. No reference annotations are read when ranking the pool."""

import math
import random
from sqlalchemy import select, or_, func

from . import inference
from .annotations import digest
from .models import (
    LearningExperiment as Experiment,
    LearningRound as Round,
    LearningSample as Sample,
    AnnotationFeedback,
    Work,
    Revision,
    DatasetItem,
    Item,
    LabelSchema,
    ModelSpec,
    now,
)
from .security import fail


def probability(value):
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError("模型未返回有效的 0–1 概率，请检查模型服务或使用随机采样。")
    return value


def uncertainty(strategy, content, signals, labels):
    if "boxes" in content:
        if strategy != "least_confidence":
            raise ValueError("图像仅支持随机和最低置信度采样。")
        if not content["boxes"]:
            return 1.0, "空检测，优先检查漏检"
        scores = signals.get("box_scores")
        if not isinstance(scores, list) or len(scores) != len(content["boxes"]):
            raise ValueError("需要每个检测框的置信度。")
        return 1 - min(map(probability, scores)), "最低框置信度"
    if strategy == "least_confidence":
        return 1 - probability(signals.get("score")), "最高类别概率较低"
    p = signals.get("probabilities")
    if not isinstance(p, dict) or set(p) != labels or len(p) < 2:
        raise ValueError(
            "需要与规范匹配的完整类别概率，请更新模型服务或使用最低置信度。"
        )
    values = sorted(map(probability, p.values()), reverse=True)
    if not math.isclose(sum(values), 1, abs_tol=1e-5):
        raise ValueError("类别概率之和必须为 1。")
    if strategy == "margin":
        return 1 - (values[0] - values[1]), "前两类概率接近"
    if strategy == "entropy":
        return -sum(v * math.log2(v) for v in values if v), "类别分布熵高"
    raise ValueError("未知采样策略。")


def check_open(exp, project):
    if (
        exp.closed
        or exp.schema_id != project.active_schema_id
        or project.status != "active"
    ):
        fail("EXPERIMENT_CLOSED", "实验已结束、项目已归档或标签规范已切换。", 409)


def candidate_query(exp):
    occupied = (
        select(Sample.item_id)
        .join(Round, Round.id == Sample.round_id)
        .join(Experiment, Experiment.id == Round.experiment_id)
        .where(
            Experiment.project_id == exp.project_id,
            Experiment.schema_id == exp.schema_id,
            Experiment.closed.is_(False),
        )
    )
    return (
        select(Work.item_id)
        .join(DatasetItem, DatasetItem.item_id == Work.item_id)
        .join(Item, Item.id == Work.item_id)
        .where(
            DatasetItem.dataset_id == exp.dataset_id,
            DatasetItem.split == "train",
            Item.project_id == exp.project_id,
            Work.schema_id == exp.schema_id,
            Work.state == "unstarted",
            or_(Work.claim_user_id.is_(None), Work.claim_expires_at < now()),
            Work.item_id.not_in(occupied),
        )
        .order_by(Item.content_hash, Work.item_id)
    )


def used_budget(db, exp):
    return db.scalar(
        select(func.count())
        .select_from(Sample)
        .join(Round, Round.id == Sample.round_id)
        .where(Round.experiment_id == exp.id)
    )


def sampling_model(db, project, strategy, model_id):
    if strategy == "random":
        if model_id:
            fail("INVALID_STRATEGY", "随机采样无需指定模型。")
        return None
    if project.task_type == "image_detection" and strategy != "least_confidence":
        fail("INVALID_STRATEGY", "图像仅支持随机和最低置信度采样。")
    model = db.get(ModelSpec, model_id) if model_id else None
    if not model or model.adapter not in ("bert", "yolo", "http"):
        fail("INVALID_MODEL", "请指定能输出概率的 BERT、YOLO 或 HTTP 模型。")
    inference.ensure_model_available(db, model, project)
    return model


def select_batch(db, job, project, check):
    batch = db.scalar(select(Round).where(Round.job_id == job.id))
    exp = db.get(Experiment, batch.experiment_id)
    check_open(exp, project)
    schema = db.get(LabelSchema, exp.schema_id)
    labels = {label["id"] for label in schema.labels}
    model = sampling_model(db, project, batch.strategy, batch.model_id)
    ids = db.scalars(candidate_query(exp)).all()
    ranked = []
    if model is None:
        random.Random(exp.seed + batch.number).shuffle(ids)
        ranked = [(None, item_id, "随机抽取", None, None) for item_id in ids]
    else:
        for item_id in ids:
            check()
            item = db.get(Item, item_id)
            content, signals = inference.predict(db, model, job, project, schema, item)
            score, reason = uncertainty(batch.strategy, content, signals, labels)
            ranked.append((score, item_id, reason, content, signals))
            # Keep only the best batch of full predictions in memory.
            if len(ranked) >= 2 * exp.batch_size:
                ranked.sort(key=lambda row: (-row[0], row[1]))
                del ranked[exp.batch_size :]
        ranked.sort(key=lambda row: (-row[0], row[1]))

    check()
    # Serialize publication across overlapping versions/experiments in this project.
    db.refresh(project, with_for_update=True)
    db.refresh(exp, with_for_update=True)
    check_open(exp, project)
    limit = min(exp.batch_size, exp.budget - used_budget(db, exp))
    chosen = []
    for score, item_id, reason, content, signals in ranked:
        if len(chosen) >= limit:
            break
        available = db.scalar(
            candidate_query(exp)
            .where(Work.item_id == item_id)
            .with_for_update(of=Work, skip_locked=True)
        )
        if not available:
            continue
        pred = None
        if model:
            pred = Revision(
                project_id=project.id,
                item_id=item_id,
                schema_id=exp.schema_id,
                source="model",
                model_id=model.id,
                content=content,
                operation_id=f"active:{batch.id}:{item_id}",
                request_hash=digest(content),
                signals={
                    **signals,
                    "review_reasons": ["manual_review_required", reason],
                },
            )
            db.add(pred)
            db.flush()
        chosen.append(
            Sample(
                round_id=batch.id,
                item_id=item_id,
                rank=len(chosen) + 1,
                score=score,
                reason=reason,
                prediction_id=pred.id if pred else None,
            )
        )
    if not chosen:
        raise ValueError(
            "训练池内没有可领取的未标注数据，请检查数据划分、领取状态和其他实验。"
        )
    db.add_all(chosen)
    return {"round_id": batch.id, "pool_size": len(ids), "selected": len(chosen)}


def require_round(db, project, round_id):
    batch = db.get(Round, round_id)
    exp = db.get(Experiment, batch.experiment_id) if batch else None
    if not exp or exp.project_id != project.id:
        fail("NOT_FOUND", "轮次不存在。", 404)
    check_open(exp, project)
    return exp


def log_feedback(db, project, revision, body):
    exp = require_round(db, project, body.round_id)
    sample = db.get(Sample, (body.round_id, revision.item_id))
    if not sample or exp.schema_id != revision.schema_id:
        fail("INVALID_SAMPLE", "该修订不属于本轮采样。", 409)
    if db.get(AnnotationFeedback, revision.id):
        return
    outcome = "unassisted"
    if sample.prediction_id:
        prediction = db.get(Revision, sample.prediction_id)

        def comparable(content):
            if "boxes" not in content:
                return content["label_id"]
            return sorted((box["label_id"], box["xyxy"]) for box in content["boxes"])

        outcome = (
            "matched"
            if comparable(prediction.content) == comparable(revision.content)
            else "changed"
        )
    db.add(
        AnnotationFeedback(
            round_id=body.round_id,
            item_id=revision.item_id,
            revision_id=revision.id,
            active_seconds=body.active_seconds,
            outcome=outcome,
        )
    )
