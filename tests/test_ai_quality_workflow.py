from pathlib import Path


WORKFLOW = Path(".github/workflows/ai-quality.yml")


def test_ai_quality_worker_runs_every_30_minutes_without_report_slot():
    text = WORKFLOW.read_text(encoding="utf-8")

    assert "cron: '0,30 0-6,8-23 * * *'" in text
    assert "cron: '30 7 * * *'" in text
    assert "cron: '0 7 * * *'" in text


def test_ai_quality_workflow_keeps_single_daily_report_and_no_worker_overlap():
    text = WORKFLOW.read_text(encoding="utf-8")

    assert "group: stax-ai-quality-queue" in text
    assert "cancel-in-progress: false" in text
    assert "github.event.schedule == '0 7 * * *' && 'ai_report' || 'ai_queue'" in text
    assert "AI_QUEUE_DRAIN_ALL: ${{ github.event_name != 'workflow_dispatch' || inputs.drain_all }}" in text
    assert "AI_QUEUE_SEND_REPORT: \"false\"" in text
