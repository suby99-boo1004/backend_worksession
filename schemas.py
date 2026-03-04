from pydantic import BaseModel
from typing import List, Optional
from datetime import date, datetime

class BulkStartRequest(BaseModel):
    user_ids: List[int]
    session_type: str      # OFFICE / OUTSIDE
    shift_type: str        # DAY / NIGHT
    place: Optional[str] = None
    task: Optional[str] = None
    is_holiday: bool = False
    at: Optional[datetime] = None  # 선택: 수동 시각(ISO datetime)

class BulkEndRequest(BaseModel):
    user_ids: List[int]
    at: Optional[datetime] = None  # 선택: 수동 시각(ISO datetime)


class BulkLeaveRequest(BaseModel):
    """월차/반차(승인 없이 즉시 반영)

    work_date: 대상 날짜(=work_date_basis)
    leave_type: LEAVE(월차) | HALF_LEAVE(반차)
    reason: 사유(선택)

    주의: 일반 직원은 본인만 등록 가능(백엔드에서 강제)
    """

    user_ids: List[int]
    work_date: date
    leave_type: str  # LEAVE | HALF_LEAVE
    reason: Optional[str] = None
