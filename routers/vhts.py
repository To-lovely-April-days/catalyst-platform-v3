"""
VHTS 路由 v2.2 — ranking 完成后立即流式输出 AI 分析
"""
import json
import asyncio
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from database import get_db, SessionLocal
from models import VHTSJob, VHTSCandidate, TaskStatus
from schemas import VHTSCreateRequest, VHTSJobResponse, VHTSCandidateResponse
from services.vhts_service import vhts_service
from services.ai_service import ai_service

router = APIRouter(prefix="/api/vhts", tags=["虚拟高通量筛选"])


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _get_db_direct():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ──────────────────────────────────────────────────────────────────
# POST /api/vhts/jobs/stream  — 全流式（排名后立即流式 AI 解读）
# ──────────────────────────────────────────────────────────────────
@router.post("/jobs/stream")
async def create_vhts_job_stream(
    req: VHTSCreateRequest,
    db: Session = Depends(get_db),
):
    job = VHTSJob(
        name=req.name or f"VHTS_{req.polymerization_type}",
        scaffold_smiles=req.scaffold_smiles,
        substituent_map=req.substituent_map,
        polymerization_type=req.polymerization_type,
        status=TaskStatus.RUNNING,
    )
    db.add(job); db.commit(); db.refresh(job)
    job_id = job.id

    queue: asyncio.Queue = asyncio.Queue()

    async def progress_cb(stage: str, pct: float, message: str):
        await queue.put({"stage": stage, "progress": round(pct, 2), "message": message})

    async def run_task():
        try:
            # enable_ai_analysis=False —— AI 由路由层流式完成
            result = await vhts_service.run_screening(
                scaffold_smiles=req.scaffold_smiles,
                substituent_map=req.substituent_map,
                polymerization_type=req.polymerization_type,
                top_k=req.top_k,
                enable_ai_analysis=False,
                progress_callback=progress_cb,
            )
            await queue.put({"_result": result})
        except Exception as e:
            await queue.put({"_error": str(e)})

    async def event_generator():
        task = asyncio.create_task(run_task())

        try:
            while True:
                item = await asyncio.wait_for(queue.get(), timeout=300.0)

                # ── 筛选（枚举/特征/预测/排名）完成 ─────────────
                if "_result" in item:
                    result      = item["_result"]
                    candidates  = result["candidates"]
                    total_cnt   = result["total"]
                    model_ver   = result["model_version"]

                    # 持久化到 DB
                    try:
                        _db = next(_get_db_direct())
                        for c in candidates:
                            _db.add(VHTSCandidate(
                                job_id=job_id,
                                smiles=c["smiles"],
                                formula=c.get("formula", ""),
                                substituents=c["substituents"],
                                predicted_activity=c["predicted_activity"],
                                predicted_pdi=c["predicted_pdi"],
                                predicted_score=c["predicted_score"],
                                predicted_rank=c["predicted_rank"],
                            ))
                        _db_job = _db.query(VHTSJob).filter(VHTSJob.id == job_id).first()
                        if _db_job:
                            _db_job.total_candidates = total_cnt
                            _db_job.screened_count   = len(candidates)
                            _db_job.model_version    = model_ver
                        _db.commit(); _db.close()
                    except Exception:
                        pass

                    # ── 立即推送排名结果 ──────────────────────────
                    yield _sse({
                        "stage":          "ranking_done",
                        "progress":       0.75,
                        "message":        f"排名完成，共筛选 {total_cnt} 个分子",
                        "top_candidates": candidates,
                        "total":          total_cnt,
                        "model_version":  model_ver,
                    })

                    # ── 开始流式 AI 分析 ──────────────────────────
                    yield _sse({
                        "stage":   "ai_analysis",
                        "progress": 0.78,
                        "message": f"AI 正在深度解读筛选结果（{ai_service.engine}）...",
                    })

                    full_ai = ""
                    try:
                        async for token in vhts_service.stream_ai_interpret(
                            scaffold_smiles=req.scaffold_smiles,
                            substituent_map=req.substituent_map,
                            polymerization_type=req.polymerization_type,
                            top_candidates=candidates,
                            total=total_cnt,
                            model_version=model_ver,
                        ):
                            full_ai += token
                            yield _sse({"stage": "ai_token", "token": token})
                    except Exception as e:
                        full_ai = f"AI 解读服务暂不可用: {e}"
                        yield _sse({"stage": "ai_token", "token": full_ai})

                    # ── 完成，更新 DB job 状态 ────────────────────
                    try:
                        _db = next(_get_db_direct())
                        _db_job = _db.query(VHTSJob).filter(VHTSJob.id == job_id).first()
                        if _db_job:
                            _db_job.status = TaskStatus.COMPLETED
                        _db.commit(); _db.close()
                    except Exception:
                        pass

                    yield _sse({
                        "stage":          "done",
                        "progress":       1.0,
                        "message":        f"全部完成，Top {len(candidates)} 已生成",
                        "top_candidates": candidates,
                        "total":          total_cnt,
                        "model_version":  model_ver,
                        "ai_analysis":    full_ai,
                        "ai_thinking":    "",
                        "ai_engine":      ai_service.engine,
                    })
                    break

                # ── 筛选出错 ──────────────────────────────────────
                if "_error" in item:
                    try:
                        _db = next(_get_db_direct())
                        _db_job = _db.query(VHTSJob).filter(VHTSJob.id == job_id).first()
                        if _db_job:
                            _db_job.status = TaskStatus.FAILED
                        _db.commit(); _db.close()
                    except Exception:
                        pass
                    yield _sse({"stage": "error", "message": item["_error"]})
                    break

                # ── 普通进度事件 ──────────────────────────────────
                yield _sse(item)

        except asyncio.TimeoutError:
            yield _sse({"stage": "error", "message": "筛选超时（300s）"})
        finally:
            task.cancel()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control":             "no-cache",
            "X-Accel-Buffering":         "no",
            "Access-Control-Allow-Origin": "*",
        },
    )


# ──────────────────────────────────────────────────────────────────
# 非流式兼容接口（保留）
# ──────────────────────────────────────────────────────────────────
@router.post("/jobs", response_model=VHTSJobResponse)
async def create_vhts_job(req: VHTSCreateRequest, db: Session = Depends(get_db)):
    job = VHTSJob(
        name=req.name or f"VHTS_{req.polymerization_type}",
        scaffold_smiles=req.scaffold_smiles,
        substituent_map=req.substituent_map,
        polymerization_type=req.polymerization_type,
        status=TaskStatus.RUNNING,
    )
    db.add(job); db.commit(); db.refresh(job)

    result = await vhts_service.run_screening(
        scaffold_smiles=req.scaffold_smiles,
        substituent_map=req.substituent_map,
        polymerization_type=req.polymerization_type,
        top_k=req.top_k,
        enable_ai_analysis=True,
    )
    for c in result["candidates"]:
        db.add(VHTSCandidate(
            job_id=job.id, smiles=c["smiles"], formula=c.get("formula", ""),
            substituents=c["substituents"], predicted_activity=c["predicted_activity"],
            predicted_pdi=c["predicted_pdi"], predicted_score=c["predicted_score"],
            predicted_rank=c["predicted_rank"],
        ))
    job.total_candidates = result["total"]
    job.screened_count   = len(result["candidates"])
    job.model_version    = result["model_version"]
    job.status           = TaskStatus.COMPLETED
    db.commit(); db.refresh(job)
    return job


# ──────────────────────────────────────────────────────────────────
# 单独流式 AI 解读
# ──────────────────────────────────────────────────────────────────
@router.get("/jobs/{job_id}/ai-analysis/stream")
async def stream_job_ai_analysis(job_id: int, db: Session = Depends(get_db)):
    job = db.query(VHTSJob).filter(VHTSJob.id == job_id).first()
    if not job:
        raise HTTPException(404, "任务不存在")
    candidates = (
        db.query(VHTSCandidate)
        .filter(VHTSCandidate.job_id == job_id)
        .order_by(VHTSCandidate.predicted_rank)
        .limit(10).all()
    )
    top_list = [
        {
            "predicted_rank":     c.predicted_rank,
            "smiles":             c.smiles,
            "substituents":       c.substituents,
            "predicted_activity": c.predicted_activity,
            "predicted_pdi":      c.predicted_pdi,
        }
        for c in candidates
    ]

    async def gen():
        yield _sse({"stage": "start", "engine": ai_service.engine})
        async for token in vhts_service.stream_ai_interpret(
            scaffold_smiles=job.scaffold_smiles,
            substituent_map=job.substituent_map,
            polymerization_type=job.polymerization_type,
            top_candidates=top_list,
            total=job.total_candidates,
            model_version=job.model_version,
        ):
            yield _sse({"token": token})
        yield _sse({"done": True})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


# ──────────────────────────────────────────────────────────────────
# CRUD
# ──────────────────────────────────────────────────────────────────
@router.get("/jobs", response_model=list[VHTSJobResponse])
async def list_jobs(skip: int = 0, limit: int = 20, db: Session = Depends(get_db)):
    return (db.query(VHTSJob).order_by(VHTSJob.created_at.desc())
            .offset(skip).limit(limit).all())


@router.get("/jobs/{job_id}", response_model=VHTSJobResponse)
async def get_job(job_id: int, db: Session = Depends(get_db)):
    job = db.query(VHTSJob).filter(VHTSJob.id == job_id).first()
    if not job:
        raise HTTPException(404, "任务不存在")
    return job


@router.get("/jobs/{job_id}/candidates", response_model=list[VHTSCandidateResponse])
async def get_candidates(job_id: int, limit: int = 50, db: Session = Depends(get_db)):
    return (db.query(VHTSCandidate).filter(VHTSCandidate.job_id == job_id)
            .order_by(VHTSCandidate.predicted_rank).limit(limit).all())


@router.post("/jobs/{job_id}/candidates/{candidate_id}/select")
async def select_candidate(job_id: int, candidate_id: int, db: Session = Depends(get_db)):
    c = db.query(VHTSCandidate).filter(
        VHTSCandidate.id == candidate_id, VHTSCandidate.job_id == job_id).first()
    if not c:
        raise HTTPException(404, "候选分子不存在")
    c.selected = True; db.commit()
    return {"ok": True, "candidate_id": candidate_id}