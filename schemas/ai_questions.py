"""The AI question log's daily retention sweep (POST /v1/internal/jobs/ai/questions/redact)."""

from typing import Optional

from schemas.common import ApiModel, BaseResponse


class QuestionRetentionData(ApiModel):
    redacted: int                                # questions whose text and context were nulled (past 90 days)


class QuestionRetentionResp(BaseResponse):
    data: Optional[QuestionRetentionData] = None
