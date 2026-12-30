from django.db import models
from django.utils import timezone


class JobStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    SUCCEEDED = "succeeded", "Succeeded"
    FAILED = "failed", "Failed"
    CANCELLED = "cancelled", "Cancelled"  # the match was over before its cards were made


class LogOutcome(models.TextChoices):
    ACCEPTED = "accepted", "Accepted"
    REJECTED = "rejected", "Rejected"
    MODEL_ERROR = "model_error", "Model error"


class GenerationJob(models.Model):
    """One job produces the two cards (one per team) for one round of one match."""

    # No index of its own: the one_job_per_round constraint starts with match_id and serves lookups.
    match_id = models.UUIDField()
    round_number = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=20, choices=JobStatus.choices, default=JobStatus.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    queued_at = models.DateTimeField(default=timezone.now)  # set again whenever the job is requeued
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["match_id", "round_number"], name="one_job_per_round"),
        ]
        indexes = [
            # The worker's "oldest pending job", asked every second. Only pending jobs are in it,
            # so it stays tiny however many finished jobs the table keeps.
            models.Index(
                fields=["created_at"],
                condition=models.Q(status="pending"),
                name="job_pending_oldest_first",
            ),
            # The cleanup's "jobs older than 30 days", every 10 minutes: without it, a scan of every
            # job kept (v5 analysis, reading note 5).
            models.Index(fields=["created_at"], name="job_created_at"),
        ]

    def __str__(self):
        return f"Job {self.match_id} round {self.round_number} ({self.status})"


class GenerationLog(models.Model):
    """One row for every attempt at one card, so failures can be reviewed later."""

    job = models.ForeignKey(GenerationJob, on_delete=models.CASCADE, related_name="logs")
    position = models.PositiveSmallIntegerField()
    attempt = models.PositiveSmallIntegerField()
    outcome = models.CharField(max_length=20, choices=LogOutcome.choices)
    problems = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.job} card {self.position} attempt {self.attempt}: {self.outcome}"
