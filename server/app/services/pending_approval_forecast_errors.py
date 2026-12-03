"""保留独立分组的成功预测，同时明确报告其他分组失败。"""

from app.services.approval_gate_errors import ApprovalGateInvalidError


class PartialForecastError(ApprovalGateInvalidError):
    def __init__(self, message: str, segments: list[dict]):
        super().__init__(message)
        self.segments = segments
