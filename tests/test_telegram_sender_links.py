from datetime import datetime

from app.config import MoscowTZ
from app.telegram.sender import (
    _message_link_label,
    build_message_link,
    filter_critical_issues,
    filter_issues_by_categories,
    format_report,
)


def test_telegram_message_link():
    issue = {
        "source": "telegram",
        "chat_id": "15",
        "conversation_id": "123",
        "dialog_link": "https://web.stax.ru/react/telegram/chat/15/123",
    }
    problem = {"message_id": "999"}

    assert build_message_link(issue, problem) == "https://web.stax.ru/react/telegram/chat/15/123/999"
    assert _message_link_label(issue, problem) == "Сообщение"


def test_client_app_message_link():
    issue = {
        "source": "client_app",
        "conversation_id": "555",
        "dialog_link": "https://web.stax.ru/react/client/chat/555",
    }
    problem = {"message_id": "777"}

    assert build_message_link(issue, problem) == "https://web.stax.ru/react/client/chat/555/777"
    assert _message_link_label(issue, problem) == "Сообщение"


def test_wazzup_falls_back_to_dialog_link():
    issue = {
        "source": "wazzup",
        "conversation_id": "abc",
        "dialog_link": "https://example.com/dialog",
    }
    problem = {"message_id": "999"}

    assert build_message_link(issue, problem) == "https://example.com/dialog"
    assert _message_link_label(issue, problem) == "Диалог"


def test_wazzup_chat_type_falls_back_to_dialog_link_without_source():
    issue = {
        "chat_type": "Wazzup: Основной канал",
        "conversation_id": "abc",
        "dialog_link": "https://example.com/wazzup/dialog",
    }
    problem = {"message_id": "999"}

    assert build_message_link(issue, problem) == "https://example.com/wazzup/dialog"
    assert _message_link_label(issue, problem) == "Диалог"


def test_no_message_id_falls_back_to_dialog_link():
    issue = {
        "source": "telegram",
        "chat_id": "15",
        "conversation_id": "123",
        "dialog_link": "https://web.stax.ru/react/telegram/chat/15/123",
    }
    problem = {}

    assert build_message_link(issue, problem) == "https://web.stax.ru/react/telegram/chat/15/123"
    assert _message_link_label(issue, problem) == "Диалог"


def test_format_report_shows_ai_processing_summary_by_source():
    period = {
        "report_start_msk": datetime(2026, 5, 29, 0, 0, tzinfo=MoscowTZ),
        "report_end_msk": datetime(2026, 5, 29, 13, 3, tzinfo=MoscowTZ),
    }
    analysis_stats = {
        "ai_candidates": 11,
        "ai_processed": 11,
        "skipped_by_filter": 8,
        "return_requests_checked": 4,
        "return_without_retention_found": 1,
        "return_task_cards_loaded": 1,
        "return_task_cards_matched": 1,
        "return_task_cards_unmatched": 0,
        "return_task_retention_found": 1,
        "source_breakdown": [
            {
                "source_name": "Диспетчеры",
                "sent_to_ai": 5,
                "ai_processed": 5,
                "return_requests_checked": 4,
                "return_without_retention_found": 1,
                "return_task_cards_matched": 1,
                "return_task_retention_found": 1,
            },
            {"source_name": "Менеджеры подписок", "sent_to_ai": 1, "ai_processed": 1},
            {"source_name": "Клиентское приложение", "sent_to_ai": 5, "ai_processed": 5},
        ],
    }

    report = format_report([], 0, period, "ok", [], analysis_stats)

    assert "🤖 AI-проверка" in report
    assert "Кандидатов обработано: 11/11" in report
    assert "Пропущено фильтром: 8" in report
    assert "Диспетчеры 5/5" in report
    assert "🧰 Кодовые проверки" in report
    assert "Сдача без удержания: найдено 1 из 4 запросов на сдачу" in report
    assert "Чат задач сдачи: карточек 1, сопоставлено 1, не найдено диалогов 0, проблем 1" in report
    assert "По источникам сдачи: Диспетчеры 1/4" in report


def test_format_report_shows_full_ai_scan_mode():
    period = {
        "report_start_msk": datetime(2026, 5, 29, 0, 0, tzinfo=MoscowTZ),
        "report_end_msk": datetime(2026, 5, 29, 19, 0, tzinfo=MoscowTZ),
    }
    analysis_stats = {
        "ai_candidates": 44,
        "ai_processed": 44,
        "full_ai_scan": True,
    }

    report = format_report([], 0, period, "ok", [], analysis_stats)

    assert "Режим: полный ручной прогон" in report


def test_format_report_shows_queue_mode_without_fake_processing_count():
    period = {
        "report_start_msk": datetime(2026, 5, 29, 0, 0, tzinfo=MoscowTZ),
        "report_end_msk": datetime(2026, 5, 29, 19, 0, tzinfo=MoscowTZ),
    }
    analysis_stats = {
        "ai_candidates": 44,
        "ai_processed": 0,
        "ai_queued": 44,
        "ai_queue_total": 92,
        "ai_mode": "queued",
    }

    report = format_report([], 0, period, "ok", [], analysis_stats, title="🧰 STAX: Кодовые проверки")

    assert report.startswith("🧰 STAX: Кодовые проверки")
    assert "Поставлено в очередь: 44" in report
    assert "Осталось в очереди: 92" in report
    assert "Кандидатов обработано: 0/44" not in report


def test_format_report_shows_daily_ai_quality_report_wording():
    period = {
        "report_start_msk": datetime(2026, 6, 2, 16, 0, tzinfo=MoscowTZ),
        "report_end_msk": datetime(2026, 6, 3, 16, 0, tzinfo=MoscowTZ),
    }
    analysis_stats = {
        "ai_candidates": 3,
        "ai_processed": 3,
        "ai_queue_total": 12,
        "ai_mode": "daily_quality_report",
    }

    report = format_report([], 0, period, "ok", [], analysis_stats, title="🤖 STAX: AI-проверка качества")

    assert report.startswith("🤖 STAX: AI-проверка качества")
    assert "Найдено AI-проблем: 3" in report
    assert "Осталось в очереди: 12" in report
    assert "Кандидатов обработано" not in report


def test_format_report_shows_compact_technical_summary():
    period = {
        "report_start_msk": datetime(2026, 6, 2, 16, 0, tzinfo=MoscowTZ),
        "report_end_msk": datetime(2026, 6, 3, 16, 0, tzinfo=MoscowTZ),
    }
    analysis_stats = {
        "loaded": 842,
        "ai_candidates": 117,
        "ai_processed": 82,
        "skipped_by_filter": 467,
        "ai_skipped_already_processed": 31,
        "ai_errors": 2,
        "source_breakdown": [
            {"source_name": "Диспетчеры", "loaded": 120, "sent_to_ai": 18, "problems": 4},
            {"source_name": "Wazzup: Основной", "loaded": 309, "sent_to_ai": 62, "problems": 6},
        ],
    }

    report = format_report([], 0, period, "ok", [], analysis_stats)

    assert "⚙️ Техника" in report
    assert "Выгружено: 842" in report
    assert "AI-кандидатов: 117" in report
    assert "AI обработал: 82" in report
    assert "Пропущено фильтром: 467" in report
    assert "Пропущено по cache: 31" in report
    assert "AI ошибок: 2" in report
    assert "📡 Источники" in report
    assert "Диспетчеры: выгружено 120 / AI 18 / проблем 4" in report
    assert "Wazzup: выгружено 309 / AI 62 / проблем 6" in report


def test_daily_ai_report_with_remaining_queue_is_partial():
    period = {
        "report_start_msk": datetime(2026, 6, 29, 16, 0, tzinfo=MoscowTZ),
        "report_end_msk": datetime(2026, 6, 30, 16, 0, tzinfo=MoscowTZ),
    }
    analysis_stats = {
        "ai_mode": "daily_quality_report",
        "ai_processed": 0,
        "ai_candidates": 0,
        "ai_queue_total": 1044,
    }

    report = format_report([], 0, period, "partial", [], analysis_stats)

    assert "Статус анализа: ⚠️ частичный" in report
    assert "⚠️ AI-отчёт частичный: в очереди ещё 1044 диалогов." in report
    assert "Осталось в очереди: 1044" in report


def test_filter_issues_by_categories_keeps_only_selected_problems():
    issues = [{
        "conversation_id": "1",
        "problems": [
            {"category": "БЕЗ_ОТВЕТА"},
            {"category": "КОНФЛИКТ"},
        ],
    }]

    filtered = filter_issues_by_categories(issues, {"БЕЗ_ОТВЕТА"})

    assert len(filtered) == 1
    assert filtered[0]["problems"] == [{"category": "БЕЗ_ОТВЕТА"}]


def test_filter_critical_issues_keeps_only_high_severity_problems():
    issues = [{
        "conversation_id": "1",
        "problems": [
            {"category": "КОНФЛИКТ", "severity": "высокая"},
            {"category": "НЕКОМПЕТЕНТНОСТЬ", "severity": "средняя"},
            {"category": "БЕЗ_ПРИВЕТСТВИЯ", "severity": "низкая"},
        ],
    }]

    filtered = filter_critical_issues(issues)

    assert len(filtered) == 1
    assert filtered[0]["problems"] == [{"category": "КОНФЛИКТ", "severity": "высокая"}]


def test_format_report_problem_card_is_compact():
    period = {
        "report_start_msk": datetime(2026, 5, 30, 0, 0, tzinfo=MoscowTZ),
        "report_end_msk": datetime(2026, 5, 30, 19, 0, tzinfo=MoscowTZ),
    }
    issue = {
        "conversation_id": "6129",
        "employee": "Глумов Дмитрий",
        "chat_type": "Диспетчеры",
        "source": "telegram",
        "chat_id": "15",
        "dialog_link": "https://web.stax.ru/react/telegram/chat/15/6129",
        "first_client_msg": "У меня стоит блок на неизвестные номера",
        "topic": "Оплата / аренда",
        "problems": [{
            "category": "КОНФЛИКТ",
            "severity": "высокая",
            "priority": "P1",
            "client_quote": "У меня стоит блок на неизвестные номера, не сможет дозвониться. Пусть напишет на вотс ап",
            "employee_quote": "+7 969 131 01 30 наберите ему самостоятельно пожалуйста",
            "description": (
                "Сотрудник повторно предложил клиенту самостоятельно позвонить водителю. "
                "Цитата сотрудника: «+7 969 131 01 30 наберите ему самостоятельно пожалуйста» "
                "Реакция на: «У меня стоит блок на неизвестные номера»"
            ),
        }],
    }

    report = format_report([issue], 1, period, "ok", [], {})

    assert "Клиент:" in report
    assert "Сотрудник:" in report
    assert "Что не так:" in report
    assert report.index("Клиент:") < report.index("Сотрудник:") < report.index("Что не так:")
    assert "Цитата сотрудника:" not in report
    assert "Реакция на:" not in report
    assert "Искать:" in report
    assert "Тема: Оплата / аренда" in report


def test_wazzup_problem_card_without_link_shows_channel_and_dialog_fallback():
    period = {
        "report_start_msk": datetime(2026, 6, 3, 0, 0, tzinfo=MoscowTZ),
        "report_end_msk": datetime(2026, 6, 3, 19, 0, tzinfo=MoscowTZ),
    }
    issue = {
        "conversation_id": "wz-dialog-1",
        "employee": "Оператор",
        "chat_type": "Wazzup: Основной",
        "source": "wazzup",
        "channel_id": "channel-42",
        "dialog_link": "",
        "first_client_msg": "Верните деньги",
        "topic": "Возврат денег",
        "problems": [{
            "category": "КОНФЛИКТ",
            "severity": "высокая",
            "priority": "P1",
            "client_quote": "Верните деньги",
            "employee_quote": "Ничем помочь не можем",
            "description": "Сотрудник отказал без следующего шага.",
        }],
    }

    report = format_report([issue], 1, period, "ok", [], {})

    assert "🔎 Искать:" in report
    assert "🆔 Channel: channel-42" in report
    assert "🆔 Dialog: wz-dialog-1" in report
    assert "Диалог:" not in report
