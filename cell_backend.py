# -*- coding: utf-8 -*-
"""
세포주 관리 백엔드 (초간단판) v0.3
=================================
요구사항 요약 반영:
1) 세포주 종류: CHO(이종), HEK293(동종)
2) ATCC 참고 기본값 자동 주입: 권장 계대 한계(continuous → 제한 없음), 배지 교체 주기(일)
3) 사용자 입력:
   - 초기설정: 현재 잔량, 최소 재고(알람), 목표 세포 농도, 플라스크 수
   - 배양 입력(매번): 세포 농도, 계대 횟수, 생존율, 오염유무
4) 앱 순서도: 초기화면 → 세포주 섹션 → 초기설정 → 배양 입력 → 계산 → 알람 → 입고 반영 → 반복

단일 파일로 실행(FastAPI + SQLite). 복잡한 성장모델/권한 제거, 필수 로직만 유지.
"""

from datetime import datetime
from typing import Optional, Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import (
    create_engine, Column, Integer, String, Float, DateTime, ForeignKey, Boolean
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker, Session
import numpy as np

# ----------------------------
# DB 기본 설정
# ----------------------------
engine = create_engine("sqlite:///./cell_minimal.db", connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()

# ----------------------------
# 모델
# ----------------------------
class CellLine(Base):
    __tablename__ = "cell_lines"
    id = Column(Integer, primary_key=True)
    name = Column(String, unique=True, index=True, nullable=False)   # CHO, HEK293
    type = Column(String, default="")                                # 이종/동종 표기용(메모)

    # ATCC 참고 필드(간단 버전)
    passage_limit = Column(Integer, nullable=True)   # 연속 계대 세포주는 보통 제한 없음(None)
    medium_change_days = Column(Float, nullable=True)
    atcc_source_url = Column(String, default="")

    # 초기설정(사용자)
    target_concentration = Column(Float, nullable=True)
    flask_count = Column(Integer, nullable=True)

    # 알림 설정
    reorder_threshold_vials = Column(Integer, default=2)

    logs = relationship("CultureLog", back_populates="cell_line", cascade="all, delete-orphan")

class CultureLog(Base):
    __tablename__ = "culture_logs"
    id = Column(Integer, primary_key=True)
    cell_line_id = Column(Integer, ForeignKey("cell_lines.id"), nullable=False)
    logged_at = Column(DateTime, default=datetime.utcnow, index=True)

    # 초기/재고/배양 입력 공용
    current_vials = Column(Integer, nullable=True)     # 현재 세포주 잔량(바이알)
    cell_concentration = Column(Float, nullable=True)  # 세포 농도
    passage_number = Column(Integer, nullable=True)    # 계대 횟수
    viability_percent = Column(Float, nullable=True)   # 생존율(%)
    contamination = Column(String, default="none")     # none/suspected/confirmed
    note = Column(String, default="")

    cell_line = relationship("CellLine", back_populates="logs")

# 테이블 생성
Base.metadata.create_all(bind=engine)

# ----------------------------
# ATCC 기본값(간단)
# ----------------------------
ATCC_DEFAULTS = {
    "CHO": {
        "type": "이종세포",
        "passage_limit": None,
        "medium_change_days": 2.0,
        "atcc_source_url": "https://www.atcc.org/products/ccl-61",
    },
    "HEK293": {
        "type": "동종세포",
        "passage_limit": None,
        "medium_change_days": 2.0,
        "atcc_source_url": "https://www.atcc.org/products/crl-1573",
    },
}

# ----------------------------
# 스키마
# ----------------------------
class CellLineCreate(BaseModel):
    name: Literal["CHO", "HEK293"]

class InitRequest(BaseModel):
    current_vials: int = Field(..., ge=0)
    reorder_threshold_vials: int = Field(2, ge=0)
    target_concentration: Optional[float] = None
    flask_count: Optional[int] = Field(None, ge=0)

class QuickLogRequest(BaseModel):
    cell_concentration: Optional[float] = None
    passage_number: Optional[int] = None
    viability_percent: Optional[float] = Field(None, ge=0, le=100)
    contamination: Literal["none", "suspected", "confirmed"] = "none"

class ReceiveInventoryRequest(BaseModel):
    added_vials: Optional[int] = Field(None, ge=0)
    set_vials: Optional[int] = Field(None, ge=0)
    note: str = "received"

# ----------------------------
# 앱
# ----------------------------
app = FastAPI(title="Minimal Cell Manager", version="0.3.0")

from contextlib import contextmanager
@contextmanager
def session_scope() -> Session:
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()

# ----------------------------
# 0) 초기 세포주 생성 + ATCC 자동값 주입
# ----------------------------
@app.post("/cell-lines")
def create_cell_line(payload: CellLineCreate):
    name = payload.name
    defaults = ATCC_DEFAULTS[name]
    with session_scope() as db:
        if db.query(CellLine).filter(CellLine.name == name).first():
            raise HTTPException(400, "Cell line already exists")
        cl = CellLine(
            name=name,
            type=defaults["type"],
            passage_limit=defaults["passage_limit"],
            medium_change_days=defaults["medium_change_days"],
            atcc_source_url=defaults["atcc_source_url"],
        )
        db.add(cl); db.commit(); db.refresh(cl)
        return {
            "id": cl.id, "name": cl.name, "type": cl.type,
            "passage_limit": cl.passage_limit, "medium_change_days": cl.medium_change_days,
            "atcc_source_url": cl.atcc_source_url
        }

@app.get("/cell-lines")
def list_cell_lines():
    with session_scope() as db:
        rows = db.query(CellLine).all()
        return [
            {
                "id": r.id, "name": r.name, "type": r.type,
                "passage_limit": r.passage_limit, "medium_change_days": r.medium_change_days,
                "atcc_source_url": r.atcc_source_url,
                "target_concentration": r.target_concentration, "flask_count": r.flask_count,
                "reorder_threshold_vials": r.reorder_threshold_vials
            }
            for r in rows
        ]

# ----------------------------
# 1) 초기설정
# ----------------------------
@app.post("/cell-lines/{cid}/initialize")
def initialize(cid: int, req: InitRequest):
    with session_scope() as db:
        cl = db.get(CellLine, cid)
        if not cl:
            raise HTTPException(404, "Not found")
        cl.target_concentration = req.target_concentration
        cl.flask_count = req.flask_count
        cl.reorder_threshold_vials = req.reorder_threshold_vials
        # 현재 재고 로그
        log = CultureLog(cell_line_id=cid, current_vials=req.current_vials, note="initialized")
        db.add(log); db.commit()
        return {"ok": True}

# ----------------------------
# 2) 로그 조회 (세포주별 섹션에 사용)
# ----------------------------
@app.get("/logs")
def list_logs(cell_line_id: Optional[int] = None, limit: int = 100):
    with session_scope() as db:
        q = db.query(CultureLog)
        if cell_line_id:
            q = q.filter(CultureLog.cell_line_id == cell_line_id)
        q = q.order_by(CultureLog.logged_at.desc()).limit(limit)
        rows = q.all()
        return [
            {
                "id": r.id, "cell_line_id": r.cell_line_id, "logged_at": r.logged_at,
                "current_vials": r.current_vials, "cell_concentration": r.cell_concentration,
                "passage_number": r.passage_number, "viability_percent": r.viability_percent,
                "contamination": r.contamination, "note": r.note
            }
            for r in rows
        ]

# ----------------------------
# 3) 배양 입력(매번)
# ----------------------------
@app.post("/cell-lines/{cid}/logs/quick")
def quick_log(cid: int, req: QuickLogRequest):
    with session_scope() as db:
        if not db.get(CellLine, cid):
            raise HTTPException(404, "Not found")
        log = CultureLog(
            cell_line_id=cid,
            cell_concentration=req.cell_concentration,
            passage_number=req.passage_number,
            viability_percent=req.viability_percent,
            contamination=req.contamination
        )
        db.add(log); db.commit(); db.refresh(log)
        return {"id": log.id, "logged_at": log.logged_at}

# ----------------------------
# 4) 재고 소진 계산(임계 도달 ETA) + 5) 알람 체크
# ----------------------------
@app.get("/cell-lines/{cid}/alerts")
def alerts(cid: int):
    with session_scope() as db:
        cl = db.get(CellLine, cid)
        if not cl:
            raise HTTPException(404, "Not found")

        # 재고 시계열
        logs = (
            db.query(CultureLog)
            .filter(CultureLog.cell_line_id == cid, CultureLog.current_vials.isnot(None))
            .order_by(CultureLog.logged_at.asc())
            .all()
        )

        reasons = []
        days_to_threshold = None
        eta = None
        latest_vials = None

        if logs:
            xs = np.array([l.logged_at.timestamp() for l in logs], dtype=float)
            ys = np.array([l.current_vials for l in logs], dtype=float)
            latest_vials = int(ys[-1])
            if len(ys) >= 2 and not np.allclose(ys, ys[0]):
                a, b = np.polyfit(xs, ys, 1)  # vials = a*t + b
                if a < 0:
                    thr = float(cl.reorder_threshold_vials)
                    t_star = (thr - b) / a
                    if t_star > xs[-1]:
                        eta = datetime.fromtimestamp(float(t_star))
                        days_to_threshold = (eta - datetime.utcnow()).total_seconds() / 86400.0
                        if days_to_threshold <= 7:
                            reasons.append(f"재고 임계치({cl.reorder_threshold_vials} vials)까지 {days_to_threshold:.1f}일")

        # 배지 교체 주기 경과
        medium_due = False
        if cl.medium_change_days:
            last_any = (
                db.query(CultureLog)
                .filter(CultureLog.cell_line_id == cid)
                .order_by(CultureLog.logged_at.desc())
                .first()
            )
            if last_any:
                elapsed = (datetime.utcnow() - last_any.logged_at).total_seconds() / 86400.0
                if elapsed >= cl.medium_change_days:
                    medium_due = True
                    reasons.append("배지 교체 시점 경과")

        # 오염
        last_log = (
            db.query(CultureLog)
            .filter(CultureLog.cell_line_id == cid)
            .order_by(CultureLog.logged_at.desc())
            .first()
        )
        contamination_flag = bool(last_log and last_log.contamination in ("suspected", "confirmed"))
        if contamination_flag:
            reasons.append(f"오염 상태: {last_log.contamination}")

        need_reorder = days_to_threshold is not None and days_to_threshold <= 7

        return {
            "need_reorder": bool(need_reorder),
            "latest_vials": latest_vials,
            "days_to_threshold": days_to_threshold,
            "eta": eta,
            "medium_change_due": medium_due,
            "contamination_flag": contamination_flag,
            "reasons": reasons,
        }

# ----------------------------
# 6) 주문 도착 → 재고 반영
# ----------------------------
@app.post("/cell-lines/{cid}/inventory/receive")
def receive(cid: int, req: ReceiveInventoryRequest):
    with session_scope() as db:
        cl = db.get(CellLine, cid)
        if not cl:
            raise HTTPException(404, "Not found")

        last = (
            db.query(CultureLog)
            .filter(CultureLog.cell_line_id == cid, CultureLog.current_vials.isnot(None))
            .order_by(CultureLog.logged_at.desc())
            .first()
        )
        last_vials = int(last.current_vials) if last and last.current_vials is not None else 0

        if req.set_vials is not None:
            new_vials = req.set_vials
        elif req.added_vials is not None:
            new_vials = last_vials + req.added_vials
        else:
            raise HTTPException(400, "added_vials or set_vials required")

        log = CultureLog(cell_line_id=cid, current_vials=new_vials, note=req.note)
        db.add(log); db.commit(); db.refresh(log)
        return {"id": log.id, "current_vials": new_vials}

# ----------------------------
# 헬스/간편 시드
# ----------------------------
@app.get("/health")
def health():
    return {"status": "ok"}

@app.post("/seed")
def seed():
    with session_scope() as db:
        for name in ["CHO", "HEK293"]:
            if not db.query(CellLine).filter(CellLine.name == name).first():
                d = ATCC_DEFAULTS[name]
                cl = CellLine(
                    name=name, type=d["type"], passage_limit=d["passage_limit"],
                    medium_change_days=d["medium_change_days"], atcc_source_url=d["atcc_source_url"],
                    reorder_threshold_vials=2
                )
                db.add(cl)
        db.commit()
        return {"ok": True}
