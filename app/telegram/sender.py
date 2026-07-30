"""
Telegram: форматирование и отправка отчёта.
"""
import time
import re
from collections import Counter
from datetime import datetime

import requests

from app.config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, DEDUP_WINDOW_DAYS, MoscowTZ
from app.logger import logger
from app.utils.text import clean_text, normalize_category


def _send_chunk(text: str) -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    resp = requests.post(
        url,
        json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "disable_web_page_preview": True},
        timeout=20,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Telegram HTTP {resp.status_code}: {resp.text[:800]}")


def send_telegram(text: str) -> None:
    chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)] or [text]
    for i, chunk in enumerate(chunks, start=1):
        _send_chunk(chunk)
        logger.info(f"[Telegram] Часть {i}/{len(chunks)} ({len(chunk)} симв.)")
        time.sleep(1)


def send_telegram_messages(messages: list[str]) -> None:
    for message in messages:
        if message:
            send_telegram(message)


def _severity_key(severity: str) -> str:
    severity = (severity or "средняя").strip().lower()
    if severity in {"высокая", "средняя", "низкая"}:
        return severity
    return "средняя"


def _severity_emoji(severity: str) -> str:
    return {"высокая": "🔴", "средняя": "🟡", "низкая": "🟢"}.get(_severity_key(severity), "⚪")


def _source_name(chat_type: str) -> str:
    chat_type = clean_text(chat_type)
    if chat_type.lower().startswith("wazzup"):
        return "Wazzup"
    return chat_type or "Неизвестный источник"


def _source_label(chat_type: str) -> str:
    source = _source_name(chat_type)
    lower = source.lower()
    if lower.startswith("wazzup"):
        emoji = "📲"
    elif source == "Диспетчеры":
        emoji = "💬"
    elif source == "Менеджеры подписок":
        emoji = "👥"
    elif source == "Клиентское приложение":
        emoji = "📱"
    else:
        emoji = "▫️"
    return f"{emoji} {source}"


def _is_wazzup_issue(issue: dict) -> bool:
    source = clean_text(issue.get("source")).lower()
    chat_type = clean_text(issue.get("chat_type")).lower()
    return source == "wazzup" or chat_type.startswith("wazzup")


def _topic_name(issue: dict) -> str:
    return clean_text(issue.get("topic")) or "Другое"


def _shorten(text: str, limit: int) -> str:
    text = clean_text(text)
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text


def _first_sentence(text: str) -> str:
    text = clean_text(text)
    match = re.search(r"(?<=[.!?])\s+", text)
    if match:
        return text[:match.start() + 1]
    return text


def _quote(text: str, limit: int = 220) -> str:
    text = _shorten(text, limit)
    if not text:
        return ""
    return f"«{text}»"


def _risk_text(problem: dict) -> str:
    text = clean_text(problem.get("reasoning")) or clean_text(problem.get("description"))
    for marker in ("Цитата сотрудника:", "Реакция на:"):
        pos = text.find(marker)
        if pos >= 0:
            text = text[:pos]
    fallback_by_category = {
        "КОНФЛИКТ": "В диалоге есть конфликтная ситуация, требующая проверки.",
        "ГРУБОСТЬ": "Возможная грубость сотрудника, требуется проверка.",
        "НЕКОМПЕТЕНТНОСТЬ": "Возможная противоречивая информация, требуется проверка.",
        "БЕЗ_ОТВЕТА": "Клиент написал, но ответа сотрудника нет.",
        "СДАЧА_БЕЗ_УДЕРЖАНИЯ": "Водителя записывают на сдачу без уточнения причины и попытки предложить решение.",
    }
    fallback = fallback_by_category.get(normalize_category(problem.get("category")), "Проблема требует проверки руководителем.")
    return _shorten(_first_sentence(text.strip(" .;—-") or fallback), 150)


def _search_quote(problem: dict) -> str:
    text = clean_text(problem.get("employee_quote")) or clean_text(problem.get("client_quote"))
    return _quote(text, 80)


def build_message_link(issue: dict, problem: dict) -> str:
    message_id = clean_text(problem.get("message_id")) or clean_text(issue.get("message_id"))
    fallback = clean_text(issue.get("dialog_link"))
    if not message_id:
        return fallback

    source = clean_text(issue.get("source")).lower()
    conversation_id = clean_text(issue.get("conversation_id"))
    chat_id = clean_text(issue.get("chat_id"))
    if source == "telegram" and chat_id and conversation_id:
        return f"https://web.stax.ru/react/telegram/chat/{chat_id}/{conversation_id}/{message_id}"
    if source == "client_app" and conversation_id:
        return f"https://web.stax.ru/react/client/chat/{conversation_id}/{message_id}"
    return fallback


def _message_link_label(issue: dict, problem: dict) -> str:
    message_id = clean_text(problem.get("message_id")) or clean_text(issue.get("message_id"))
    source = clean_text(issue.get("source")).lower()
    if message_id and source in {"telegram", "client_app"}:
        return "Сообщение"
    return "Диалог"


def _priority(problem: dict) -> str:
    priority = clean_text(problem.get("priority")).upper()
    if priority in {"P1", "P2", "P3"}:
        return priority
    category = normalize_category(problem.get("category"))
    severity = _severity_key(problem.get("severity"))
    if category in {"БЕЗ_ОТВЕТА", "ГРУБОСТЬ"}:
        return "P1"
    if category == "КОНФЛИКТ" and severity == "высокая":
        return "P1"
    if category in {"КОНФЛИКТ", "НЕКОМПЕТЕНТНОСТЬ"} and severity in {"высокая", "средняя"}:
        return "P2"
    if category == "СДАЧА_БЕЗ_УДЕРЖАНИЯ" and severity in {"высокая", "средняя"}:
        return "P2"
    return "P3"


def _flatten_issues(issues: list) -> list:
    rows = []
    for issue in issues:
        for problem in issue.get("problems", []):
            rows.append({
                "issue": issue,
                "problem": problem,
                "category": normalize_category(problem.get("category")),
                "severity": _severity_key(problem.get("severity")),
                "priority": _priority(problem),
            })
    return rows


def _priority_sort_key(row: dict) -> tuple:
    priority_order = {"P1": 0, "P2": 1, "P3": 2}
    severity_order = {"высокая": 0, "средняя": 1, "низкая": 2}
    return (
        priority_order.get(row["priority"], 3),
        severity_order.get(row["severity"], 3),
        row["category"],
    )


def _select_detail_rows(rows: list) -> list:
    p1_rows = [
        r for r in rows
        if r["severity"] != "низкая" and (r["priority"] == "P1" or r["severity"] == "высокая")
    ]
    p2_rows = [r for r in rows if r not in p1_rows and r["priority"] == "P2" and r["severity"] != "низкая"]
    return sorted((p1_rows + p2_rows[:3])[:5], key=_priority_sort_key)


def _format_problem_card(row: dict, idx: int) -> list[str]:
    issue = row["issue"]
    problem = row["problem"]
    emp = clean_text(issue.get("employee")) or "Без ответа"
    chat = _source_label(issue.get("chat_type"))
    conv_id = clean_text(issue.get("conversation_id"))
    link = build_message_link(issue, problem)
    channel_id = clean_text(issue.get("channel_id"))
    first_msg = clean_text(issue.get("first_client_msg"))
    topic = _topic_name(issue)
    client_quote = clean_text(problem.get("client_quote")) or first_msg
    employee_quote = clean_text(problem.get("employee_quote"))
    search_quote = _search_quote(problem)
    risk = _risk_text(problem)

    header = f"{idx}. {_severity_emoji(row['severity'])} {row['category']} — {chat}"
    if emp and emp != "Без ответа":
        header += f" — {emp}"

    lines = ["", header]
    if client_quote:
        lines.append(f"Клиент: {_quote(client_quote, 170)}")
    if employee_quote:
        lines.append(f"Сотрудник: {_quote(employee_quote, 170)}")
    elif row["category"] == "БЕЗ_ОТВЕТА":
        lines.append("Сотрудник: ответа нет")
    lines.append(f"Что не так: {risk}")
    if search_quote:
        lines.append(f"🔎 Искать: {search_quote}")
    if topic and topic != "Другое":
        lines.append(f"Тема: {topic}")
    if _is_wazzup_issue(issue) and not link:
        if channel_id:
            lines.append(f"🆔 Channel: {channel_id}")
        if conv_id:
            lines.append(f"🆔 Dialog: {conv_id}")
    else:
        if conv_id:
            lines.append(f"ID: {conv_id}")
    if link:
        lines.append(f"{_message_link_label(issue, problem)}: {link}")
    return lines


def _analysis_status_text(run_status: str, analysis_stats: dict | None) -> str:
    if run_status == "error":
        return "❌ ошибка"
    if run_status == "partial":
        return "⚠️ частичный"
    return "✅ полный"


def _partial_analysis_warning(run_status: str, analysis_stats: dict | None) -> str:
    if run_status != "partial":
        return ""
    if analysis_stats:
        ai_mode = clean_text(analysis_stats.get("ai_mode")).lower()
        queue_total = int(analysis_stats.get("ai_queue_total") or 0)
        if ai_mode == "daily_quality_report" and queue_total:
            return f"⚠️ AI-отчёт частичный: в очереди ещё {queue_total} диалогов."
        processed = int(analysis_stats.get("ai_processed") or 0)
        candidates = int(analysis_stats.get("ai_candidates") or analysis_stats.get("sent_to_ai") or 0)
        if candidates:
            return f"⚠️ Анализ выполнен частично: AI обработал {processed} из {candidates} кандидатов."
    return "⚠️ Анализ выполнен частично: AI был недоступен на части диалогов."


def filter_issues_by_categories(issues: list, categories: set[str]) -> list:
    wanted = {normalize_category(category) for category in categories}
    filtered = []
    for issue in issues or []:
        problems = [
            problem for problem in issue.get("problems", [])
            if normalize_category(problem.get("category")) in wanted
        ]
        if problems:
            copy = dict(issue)
            copy["problems"] = problems
            filtered.append(copy)
    return filtered


def filter_critical_issues(issues: list) -> list:
    filtered = []
    for issue in issues or []:
        problems = [
            problem for problem in issue.get("problems", [])
            if _severity_key(problem.get("severity")) == "высокая"
        ]
        if problems:
            copy = dict(issue)
            copy["problems"] = problems
            filtered.append(copy)
    return filtered


def _ai_summary_lines(analysis_stats: dict | None) -> list[str]:
    if not analysis_stats:
        return []

    candidates = int(analysis_stats.get("ai_candidates") or analysis_stats.get("sent_to_ai") or 0)
    processed = int(analysis_stats.get("ai_processed") or 0)
    queued = int(analysis_stats.get("ai_queued") or analysis_stats.get("queued_for_ai") or 0)
    queue_total = int(analysis_stats.get("ai_queue_total") or 0)
    ai_mode = clean_text(analysis_stats.get("ai_mode")).lower()
    skipped_filter = int(analysis_stats.get("skipped_by_filter") or 0)
    skipped_done = int(analysis_stats.get("ai_skipped_already_processed") or 0)
    skipped_low = int(analysis_stats.get("ai_skipped_low_priority") or 0)
    errors = int(analysis_stats.get("ai_errors") or 0)
    return_checked = int(analysis_stats.get("return_requests_checked") or 0)
    return_found = int(analysis_stats.get("return_without_retention_found") or 0)
    return_task_cards = int(analysis_stats.get("return_task_cards_loaded") or 0)
    return_task_matched = int(analysis_stats.get("return_task_cards_matched") or 0)
    return_task_unmatched = int(analysis_stats.get("return_task_cards_unmatched") or 0)
    return_task_found = int(analysis_stats.get("return_task_retention_found") or 0)
    return_task_error = int(analysis_stats.get("return_task_fetch_error") or 0)
    full_ai_scan = bool(analysis_stats.get("full_ai_scan"))

    has_ai_stats = any((candidates, queued, queue_total, skipped_filter, skipped_done, skipped_low, errors, full_ai_scan))
    has_return_stats = bool(
        return_checked or return_found or return_task_cards
        or return_task_matched or return_task_unmatched or return_task_found
        or return_task_error
    )
    if not has_ai_stats and not has_return_stats:
        return []

    lines = []
    if has_ai_stats:
        lines.append("🤖 AI-проверка")
        if ai_mode == "queued":
            lines.append(f"Поставлено в очередь: {queued or candidates}")
        elif ai_mode == "daily_quality_report":
            lines.append(f"Найдено AI-проблем: {processed}")
        else:
            lines.append(f"Кандидатов обработано: {processed}/{candidates}")
        if queued:
            if ai_mode != "queued":
                lines.append(f"Поставлено в очередь: {queued}")
        if queue_total:
            lines.append(f"Осталось в очереди: {queue_total}")
        if full_ai_scan:
            lines.append("Режим: полный ручной прогон")
        if skipped_filter:
            lines.append(f"Пропущено фильтром: {skipped_filter}")
        if skipped_done:
            lines.append(f"Уже обработано ранее: {skipped_done}")
        if skipped_low:
            lines.append(f"Пропущено из-за лимитов: {skipped_low}")
        if errors:
            lines.append(f"AI ошибок: {errors}")

        by_source: dict[str, dict[str, int]] = {}
        for row in analysis_stats.get("source_breakdown", []) or []:
            name = _source_name(row.get("source_name"))
            sent = int(row.get("sent_to_ai") or 0)
            done = int(row.get("ai_processed") or 0)
            if not sent and not done:
                continue
            current = by_source.setdefault(name, {"sent": 0, "done": 0})
            current["sent"] += sent
            current["done"] += done

        if by_source:
            parts = [f"{name} {counts['done']}/{counts['sent']}" for name, counts in by_source.items()]
            lines.append(f"По источникам AI: {', '.join(parts)}")

    if has_return_stats:
        if lines:
            lines.append("")
        lines += [
            "🧰 Кодовые проверки",
            f"Сдача без удержания: найдено {return_found} из {return_checked} запросов на сдачу",
        ]
        if return_task_error:
            lines.append("Чат задач сдачи: не удалось прочитать Telegram updates")
        elif return_task_cards or return_task_matched or return_task_unmatched or return_task_found:
            lines.append(
                "Чат задач сдачи: "
                f"карточек {return_task_cards}, "
                f"сопоставлено {return_task_matched}, "
                f"не найдено диалогов {return_task_unmatched}, "
                f"проблем {return_task_found}"
            )
        return_by_source: dict[str, dict[str, int]] = {}
        for row in analysis_stats.get("source_breakdown", []) or []:
            checked = int(row.get("return_requests_checked") or 0)
            found = int(row.get("return_without_retention_found") or 0)
            if not checked and not found:
                continue
            name = _source_name(row.get("source_name"))
            current = return_by_source.setdefault(name, {"checked": 0, "found": 0})
            current["checked"] += checked
            current["found"] += found

        if return_by_source:
            parts = [
                f"{name} {counts['found']}/{counts['checked']}"
                for name, counts in return_by_source.items()
            ]
            lines.append(f"По источникам сдачи: {', '.join(parts)}")

    return lines


def _technical_summary_lines(analysis_stats: dict | None) -> list[str]:
    if not analysis_stats:
        return []

    loaded = int(analysis_stats.get("loaded") or 0)
    candidates = int(analysis_stats.get("ai_candidates") or analysis_stats.get("sent_to_ai") or 0)
    processed = int(analysis_stats.get("ai_processed") or 0)
    skipped_filter = int(analysis_stats.get("skipped_by_filter") or 0)
    skipped_cache = int(analysis_stats.get("ai_skipped_already_processed") or 0)
    errors = int(analysis_stats.get("ai_errors") or 0)
    has_tech = any((loaded, candidates, processed, skipped_filter, skipped_cache, errors))

    source_rows: dict[str, dict[str, int]] = {}
    for row in analysis_stats.get("source_breakdown", []) or []:
        name = _source_name(row.get("source_name"))
        current = source_rows.setdefault(name, {"loaded": 0, "ai": 0, "problems": 0})
        current["loaded"] += int(row.get("loaded") or 0)
        current["ai"] += int(row.get("sent_to_ai") or row.get("queued_for_ai") or 0)
        current["problems"] += int(row.get("problems") or 0)

    if not has_tech and not source_rows:
        return []

    lines = [
        "⚙️ Техника",
        f"Выгружено: {loaded}",
        f"AI-кандидатов: {candidates}",
        f"AI обработал: {processed}",
        f"Пропущено фильтром: {skipped_filter}",
        f"Пропущено по cache: {skipped_cache}",
        f"AI ошибок: {errors}",
    ]

    if source_rows:
        lines += ["", "📡 Источники"]
        for name, counts in list(source_rows.items())[:5]:
            lines.append(
                f"{name}: выгружено {counts['loaded']} / "
                f"AI {counts['ai']} / проблем {counts['problems']}"
            )

    return lines


def format_report(fresh_issues: list, total_count: int, period: dict,
                  run_status: str, weekly_top: list, analysis_stats: dict | None = None,
                  title: str = "🔍 STAX AI Analyzer") -> str:
    start_msk = period["report_start_msk"]
    end_msk = period["report_end_msk"]
    period_str = f"{start_msk:%d.%m %H:%M} — {end_msk:%d.%m %H:%M} МСК"

    rows = _flatten_issues(fresh_issues)
    total_new = len(rows)
    hidden_repeats = max(0, total_count - total_new)
    status_text = _analysis_status_text(run_status, analysis_stats)
    partial_warning = _partial_analysis_warning(run_status, analysis_stats)
    ai_summary_lines = _ai_summary_lines(analysis_stats)
    technical_summary_lines = _technical_summary_lines(analysis_stats)

    if not fresh_issues:
        lines = [
            title,
            f"Период: {period_str}",
            "",
            "📊 Сводка",
            "Проблемных диалогов: 0",
            "Всего проблем: 0",
            f"Повторов скрыто: {hidden_repeats}",
            f"Статус анализа: {status_text}",
        ]
        if partial_warning:
            lines.append(partial_warning)
        if ai_summary_lines:
            lines += [""] + ai_summary_lines
        if technical_summary_lines:
            lines += [""] + technical_summary_lines
        lines += ["", "Проблем не обнаружено."]
        body = "\n".join(lines)
        if total_count > 0:
            body += f"\n(Найдено {total_count} проблем, все уже репортились ранее за {DEDUP_WINDOW_DAYS} дней.)"
    else:
        sev_counts = Counter(row["severity"] for row in rows)
        category_counts = Counter(row["category"] for row in rows)
        source_counts = Counter(_source_name(row["issue"].get("chat_type")) for row in rows)
        topic_counts = Counter(_topic_name(row["issue"]) for row in rows)

        lines = [
            title,
            f"Период: {period_str}",
            "",
            "📊 Сводка",
            f"Проблемных диалогов: {len(fresh_issues)}",
            f"Всего проблем: {total_new}",
            f"Повторов скрыто: {hidden_repeats}",
            f"Статус анализа: {status_text}",
        ]
        if partial_warning:
            lines.append(partial_warning)
        if ai_summary_lines:
            lines += [""] + ai_summary_lines
        lines += [
            "",
            "🚦 Риски",
            f"🔴 Критичные: {sev_counts['высокая']}",
            f"🟡 Средние: {sev_counts['средняя']}",
            f"🟢 Низкие: {sev_counts['низкая']}",
            "",
            "📌 По категориям",
        ]

        for category, count in category_counts.most_common():
            max_sev = "высокая" if any(r["category"] == category and r["severity"] == "высокая" for r in rows) else (
                "средняя" if any(r["category"] == category and r["severity"] == "средняя" for r in rows) else "низкая"
            )
            lines.append(f"{_severity_emoji(max_sev)} {category} — {count}")

        visible_topics = [(topic, count) for topic, count in topic_counts.most_common(5) if topic != "Другое" or count > 1]
        if visible_topics:
            lines += ["", "🧩 По темам"]
            for topic, count in visible_topics:
                lines.append(f"{topic} — {count}")

        lines += ["", "👥 По источникам"]
        for source, count in source_counts.most_common():
            lines.append(f"{source} — {count}")

        detail_rows = _select_detail_rows(rows)

        lines += ["", "🔥 Проверить в первую очередь"]
        if not detail_rows:
            lines.append("Нет новых P1/P2 диалогов. Низкие проблемы учтены только в статистике.")
        else:
            for idx, row in enumerate(detail_rows, start=1):
                lines.extend(_format_problem_card(row, idx))

        if len(detail_rows) < total_new:
            lines.append("")
            lines.append("Показаны только самые важные диалоги. Остальные придут отдельным сообщением.")

        if technical_summary_lines:
            lines += [""] + technical_summary_lines

        lines += [
            "",
            "🧭 Что сделать",
            "1. Проверить критичные диалоги.",
            "2. Разобрать повторяющиеся проблемы с отделом.",
            "3. Средние и низкие проблемы временно не выводятся в Telegram.",
        ]

        body = "\n".join(lines)

    # Еженедельный топ (по воскресеньям)
    if datetime.now(MoscowTZ).weekday() == 6 and weekly_top:
        body += "\n\n📊 Итоги недели — топ сотрудников по проблемам:\n"
        for i, row in enumerate(weekly_top, start=1):
            body += f"{i}. {row['employee']}: {row['problems']} проблем\n"

    body += "\nАнализ выполнен автоматически."
    return body


def format_additional_report(fresh_issues: list) -> str:
    rows = sorted(_flatten_issues(fresh_issues), key=_priority_sort_key)
    detail_rows = _select_detail_rows(rows)
    hidden_rows = [row for row in rows if row not in detail_rows]
    if not hidden_rows:
        return ""

    lines = [
        "📋 Остальные проблемы",
        "Полный список проблем, которые не попали в главный блок.",
    ]
    for idx, row in enumerate(hidden_rows, start=1):
        lines.extend(_format_problem_card(row, idx))
    return "\n".join(lines)
