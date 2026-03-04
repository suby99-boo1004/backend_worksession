from __future__ import annotations

from datetime import datetime, timezone
import datetime as dt

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from sqlalchemy import text

from app.core.db import get_db
from app.core.deps import get_current_user
from app.models.user import User
from app.models.work_session import WorkSession
from app.modules.attendance.utils import calc_work_date_basis
from app.modules.attendance.records_service import upsert_attendance_records_for_users
from app.modules.work_sessions.schemas import BulkEndRequest, BulkStartRequest, BulkLeaveRequest

router = APIRouter(prefix="/api/work-sessions", tags=["Work Sessions"])


def _role_code(db: Session, user: User) -> str | None:
    role_id = getattr(user, "role_id", None)
    if not role_id:
        return None
    return db.execute(text("SELECT code FROM roles WHERE id = :id"), {"id": role_id}).scalar()


def _is_admin_or_operator(db: Session, user: User) -> bool:
    code = _role_code(db, user)
    return code in ("ADMIN", "OPERATOR")


def _restrict_user_ids(db: Session, current_user: User, requested: list[int]) -> list[int]:
    """일반 직원은 '본인만' 조작 가능하도록 서버에서 강제한다."""
    if _is_admin_or_operator(db, current_user):
        return requested
    return [int(current_user.id)]


@router.post("/bulk/start")
def bulk_start(
    body: BulkStartRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """여러 사용자(또는 1명) 출근/세션 시작.

    ✅ 정책(업링크 v현재)
    - 일반 직원은 본인만 조작 가능(서버에서 강제)
    - 진행 중 세션이 있을 때 같은 타입(OFFICE→OFFICE 등)은 중복 시작 방지
    - 진행 중 세션이 있을 때 다른 타입(OFFICE→OUTSIDE 등)은 '전환' 처리:
        기존 세션 종료(end_at=now) 후 새 세션을 즉시 시작
    """
    now = datetime.now(timezone.utc)
    effective_now = body.at.astimezone(timezone.utc) if getattr(body, "at", None) else now

    created = 0
    skipped_open = 0
    # (예전에는 같은 shift/basis 중복 생성을 막았으나,
    #  OFFICE→OUTSIDE→OFFICE 같은 현실 전환을 위해 제거)
    touched_basis: list[tuple[int, dt.date]] = []

    target_user_ids = _restrict_user_ids(db, current_user, body.user_ids)

    for user_id in target_user_ids:
        basis = calc_work_date_basis(effective_now, None, body.shift_type)

        # 1) 진행 중 세션이 있으면:
        #    - 동일 타입이면 무시(중복 방지)
        #    - 다른 타입이면 '전환' 처리(기존 세션 종료 후 새 세션 생성)
        open_session = (
            db.query(WorkSession)
            .filter(WorkSession.user_id == user_id, WorkSession.end_at.is_(None))
            .order_by(WorkSession.start_at.desc())
            .first()
        )
        if open_session:
            if open_session.session_type == body.session_type:
                skipped_open += 1
                continue

            # 전환: 기존 세션 종료
            open_session.end_at = effective_now
            open_session.work_date_basis = calc_work_date_basis(open_session.start_at, effective_now, open_session.shift_type)
            touched_basis.append((user_id, open_session.work_date_basis))

            # 새 세션 생성(shift/basis는 동일하게 유지하는 것이 현장 기준에 더 자연스러움)
            basis = open_session.work_date_basis
            session = WorkSession(
                user_id=user_id,
                session_type=body.session_type,
                shift_type=open_session.shift_type,
                start_at=effective_now,
                end_at=None,
                work_date_basis=basis,
                place=body.place,
                task=body.task,
                is_holiday=body.is_holiday,
                source="bulk",
            )
            db.add(session)
            created += 1
            touched_basis.append((user_id, basis))
            continue

        session = WorkSession(
            user_id=user_id,
            session_type=body.session_type,
            shift_type=body.shift_type,
            start_at=effective_now,
            end_at=None,
            work_date_basis=basis,
            place=body.place,
            task=body.task,
            is_holiday=body.is_holiday,
            source="bulk",
        )
        db.add(session)
        created += 1
        touched_basis.append((user_id, basis))

    # work_sessions 변경사항을 DB에 반영한 뒤, 근태 확정 테이블(attendance_records)을 갱신
    db.flush()
    if touched_basis:
        user_ids = [u for u, _b in touched_basis]
        basis_dates = [b for _u, b in touched_basis]
        upsert_attendance_records_for_users(db=db, user_ids=user_ids, basis_dates=basis_dates)

    db.commit()
    return {"created": created, "skipped_open": skipped_open}


@router.post("/bulk/end")
def bulk_end(
    body: BulkEndRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """여러 사용자(또는 1명) 퇴근/세션 종료.

    - end_at 설정
    - NIGHT 세션은 퇴근 시점 기준으로 work_date_basis를 다시 확정(다음날 귀속 보장)
    """
    now = datetime.now(timezone.utc)
    effective_now = body.at.astimezone(timezone.utc) if getattr(body, "at", None) else now

    target_user_ids = _restrict_user_ids(db, current_user, body.user_ids)

    sessions = (
        db.query(WorkSession)
        .filter(
            WorkSession.user_id.in_(target_user_ids),
            WorkSession.end_at.is_(None),
        )
        .all()
    )

    for s in sessions:
        s.end_at = effective_now
        s.work_date_basis = calc_work_date_basis(s.start_at, s.end_at, s.shift_type)

    db.flush()
    if sessions:
        user_ids = [int(s.user_id) for s in sessions]
        basis_dates = [s.work_date_basis for s in sessions]
        upsert_attendance_records_for_users(db=db, user_ids=user_ids, basis_dates=basis_dates)

    db.commit()
    return {"ended": len(sessions)}


@router.post("/bulk/leave")
def bulk_leave(
    body: BulkLeaveRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """월차/반차 등록(승인 없이 즉시 반영)

    - LEAVE(월차): 8시간
    - HALF_LEAVE(반차): 4시간

    일반 직원은 본인만 등록 가능.
    """
    if body.leave_type not in ("LEAVE", "HALF_LEAVE"):
        raise HTTPException(status_code=400, detail="leave_type은 LEAVE 또는 HALF_LEAVE 이어야 합니다.")

    target_user_ids = _restrict_user_ids(db, current_user, body.user_ids)

    # 날짜는 KST 기준으로 입력되므로, DB에는 UTC 00:00 기준으로 저장(=KST 09:00)
    start_utc = datetime(body.work_date.year, body.work_date.month, body.work_date.day, 0, 0, tzinfo=timezone.utc)
    hours = 8 if body.leave_type == "LEAVE" else 4
    end_utc = start_utc + dt.timedelta(hours=hours)

    created = 0
    touched_basis: list[tuple[int, dt.date]] = []

    for user_id in target_user_ids:
        # 같은 날짜에 월차/반차 중복 등록 방지
        exists = (
            db.query(WorkSession.id)
            .filter(
                WorkSession.user_id == user_id,
                WorkSession.work_date_basis == body.work_date,
                WorkSession.session_type.in_(["LEAVE", "HALF_LEAVE"]),
            )
            .first()
            is not None
        )
        if exists:
            continue

        s = WorkSession(
            user_id=user_id,
            session_type=body.leave_type,
            shift_type="DAY",
            start_at=start_utc,
            end_at=end_utc,
            work_date_basis=body.work_date,
            place=None,
            task=(body.reason or None),
            is_holiday=False,
            source="manual",
        )
        db.add(s)
        created += 1
        touched_basis.append((user_id, body.work_date))

    db.flush()
    if touched_basis:
        user_ids = [u for u, _b in touched_basis]
        basis_dates = [b for _u, b in touched_basis]
        upsert_attendance_records_for_users(db=db, user_ids=user_ids, basis_dates=basis_dates)

    db.commit()
    return {"created": created}


@router.delete("/leave/{session_id}")
def delete_leave_session(
    session_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """월차/반차 삭제 (관리자+운영자만)

    - 승인/반려는 사용하지 않음
    - 삭제는 관리자/운영자만 허용
    """
    if not _is_admin_or_operator(db, current_user):
        raise HTTPException(status_code=403, detail="관리자/운영자만 월차/반차를 수정/삭제할 수 있습니다.")

    ws = db.query(WorkSession).filter(WorkSession.id == session_id).first()
    if not ws:
        raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다.")
    if ws.session_type not in ("LEAVE", "HALF_LEAVE"):
        raise HTTPException(status_code=400, detail="월차/반차 세션만 삭제할 수 있습니다.")

    basis = ws.work_date_basis
    user_id = int(ws.user_id)
    db.delete(ws)
    db.flush()

    upsert_attendance_records_for_users(db=db, user_ids=[user_id], basis_dates=[basis])
    db.commit()
    return {"deleted": True}
