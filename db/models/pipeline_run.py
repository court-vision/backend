"""
Pipeline Run Model

Tracks pipeline execution history for auditing and idempotency.
Each pipeline execution creates a record with status, timing, and error info.
"""

import uuid

from peewee import (
    UUIDField,
    CharField,
    DateTimeField,
    IntegerField,
    TextField,
)

from db.base import BaseModel


class PipelineRun(BaseModel):
    """
    Tracks individual pipeline execution runs.

    Attributes:
        id: Unique identifier for the run
        pipeline_name: Name of the pipeline (e.g., "daily_player_stats")
        started_at: When the pipeline started
        completed_at: When the pipeline finished (null if still running)
        status: Current status (running, success, failed)
        records_processed: Number of records processed
        error_message: Error details if failed
    """

    id = UUIDField(primary_key=True, default=uuid.uuid4)
    pipeline_name = CharField(max_length=50, index=True)
    started_at = DateTimeField()
    completed_at = DateTimeField(null=True)
    status = CharField(max_length=20, index=True)  # running, success, failed
    records_processed = IntegerField(default=0)
    error_message = TextField(null=True)

    class Meta:
        table_name = "pipeline_runs"
        schema = "nba"
        # Migration 0033 adds (pipeline_name, started_at DESC) and, over the
        # success rows only, (pipeline_name, completed_at DESC): the "newest
        # run" reads of data-platform's dashboard and gates. Meta.indexes'
        # tuple form has no DESC or WHERE, so they are not listed here.

    def __repr__(self) -> str:
        return (
            f"<PipelineRun("
            f"id={self.id}, "
            f"pipeline={self.pipeline_name}, "
            f"status={self.status})>"
        )

    @classmethod
    def get_latest_successful(cls, pipeline_name: str) -> "PipelineRun | None":
        """
        Get the most recent successful run for a pipeline.

        Args:
            pipeline_name: Name of the pipeline

        Returns:
            The latest successful run, or None if none found
        """
        return (
            cls.select()
            .where(
                (cls.pipeline_name == pipeline_name) & (cls.status == "success")
            )
            .order_by(cls.completed_at.desc())
            .first()
        )
