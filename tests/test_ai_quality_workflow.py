from pathlib import Path


WORKFLOW = Path(".github/workflows/ai-quality.yml")
RESET_WORKFLOW = Path(".github/workflows/reset-ai-queues.yml")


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


def test_reset_ai_queues_workflow_requires_confirmation_and_database_only():
    text = RESET_WORKFLOW.read_text(encoding="utf-8")

    assert "workflow_dispatch:" in text
    assert "RESET_CONFIRM: ${{ inputs.confirm }}" in text
    assert "RESET_AI_REPORT_ITEMS: ${{ inputs.reset_report_items }}" in text
    assert "DATABASE_URL: ${{ secrets.DATABASE_URL }}" in text
    assert "TELEGRAM_BOT_TOKEN" not in text
    assert "GROQ_API_KEY" not in text
    assert "GEMINI_API_KEY" not in text
