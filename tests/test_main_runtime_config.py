from pathlib import Path


MAIN = Path("app/main.py")


def test_daily_runtime_does_not_run_dispatcher_sla_report():
    text = MAIN.read_text(encoding="utf-8")

    assert "check_dispatcher_sla=chat_type == \"Диспетчеры\"" not in text
    assert "format_slow_responses_text_report" not in text
    assert "slow_responses_json_report" not in text
