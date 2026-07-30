"""
STAX AI QA Monitor — точка входа.
Запускается GitHub Actions:
- 17:00 МСК: кодовые проверки за период 16:00-16:00 и постановка AI-очереди.
- Каждые 30 минут: тихий AI-прогон очереди без Telegram-шума.
- 10:00 МСК: один AI-отчёт качества общения за предыдущий отчётный день.
"""
import os
import sys
import json
from datetime import date, datetime, time, timedelta

from app import config
from app.ai.providers import get_stats as ai_stats
from app.analyzers.ai_analyzer import analyze_with_ai
from app.analyzers.dispatcher_sla import (
    format_slow_responses_text_report,
    slow_responses_json_report,
)
from app.analyzers.pipeline import analyze_return_tasks_for_source, analyze_source
from app.config import (
    TG_ENDPOINTS, CLIENT_APP_URL, WAZZUP_MESSAGES_URL_TEMPLATE,
    AI_FAILURE_THRESHOLD, CONFIDENCE_THRESHOLD, DEDUP_WINDOW_DAYS, MoscowTZ,
    RETURN_TASKS_CHAT_ID, RETURN_TASKS_UPDATES_LIMIT, TELEGRAM_BOT_TOKEN,
    AI_QUEUE_DAY_LIMIT, AI_QUEUE_NIGHT_LIMIT,
)
from app.db.postgres import (
    get_connection, init_db,
    is_duplicate_problem, record_problem, update_employee_stats,
    get_weekly_top_offenders, record_run_start, record_run_finish,
    get_ai_processed_conversation_keys, record_ai_processed_dialogs,
    get_integration_state, set_integration_state,
    enqueue_ai_analysis_candidates, fetch_ai_queue_batch,
    get_ai_queue_counts, mark_ai_queue_attempted, mark_ai_queue_processed,
    fetch_pending_ai_quality_report_items, mark_ai_quality_report_items_reported,
    reset_ai_queues, store_ai_quality_report_items,
)
from app.exporters.base import fetch_conversations
from app.exporters.telegram_return_tasks import fetch_return_tasks_from_updates
from app.exporters.wazzup import fetch_wazzup_channels
from app.logger import logger
from app.telegram.sender import (
    filter_critical_issues,
    filter_issues_by_categories,
    format_additional_report,
    format_report,
    send_telegram_messages,
)
from app.utils.text import clean_text, normalize_category
from app.utils.time_utils import get_period_timestamps, get_rolling_24h_period_timestamps

try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass


TRUE_ENV_VALUES = {"1", "true", "yes", "y", "on", "да"}
NO_REPLY_CATEGORIES = {"БЕЗ_ОТВЕТА"}
CODE_SERVICE_CATEGORIES = {"СДАЧА_БЕЗ_УДЕРЖАНИЯ"}


def _env_flag(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in TRUE_ENV_VALUES


def _optional_int(value: str):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning(f"{name}={raw!r} не число, использую {default}")
        return default


def _is_night_ai_window(now_msk: datetime | None = None) -> bool:
    now_msk = now_msk or datetime.now(MoscowTZ)
    return now_msk.hour >= 20 or now_msk.hour < 9


def _problem_count(issues: list) -> int:
    return sum(len(issue.get("problems", [])) for issue in issues or [])


def _date_env(name: str, default: date) -> date:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return date.fromisoformat(raw)
    except ValueError:
        logger.warning(f"{name}={raw!r} не дата YYYY-MM-DD, использую {default}")
        return default


def _coerce_date(value, default: date) -> date:
    if isinstance(value, date):
        return value
    if isinstance(value, datetime):
        return value.date()
    text = clean_text(value)
    if not text:
        return default
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return default


def _ai_report_period(report_date: date) -> dict:
    report_end_msk = datetime.combine(report_date, time(hour=16), tzinfo=MoscowTZ)
    report_start_msk = report_end_msk - timedelta(days=1)
    return {
        "report_start_msk": report_start_msk,
        "report_end_msk": report_end_msk,
        "analysis_date": report_date,
        "period_mode": "ai_quality_report",
    }


def dedup_and_record(conn, all_issues: list) -> tuple[list, int]:
    """Дедуплицируем через PostgreSQL, записываем каждую проблему."""
    fresh_issues = []
    total_count = 0

    for issue in all_issues:
        cid = issue["conversation_id"]
        emp = clean_text(issue.get("employee")) or "Без ответа"
        ct = issue.get("chat_type", "")
        new_problems = []

        for p in issue["problems"]:
            cat = normalize_category(p.get("category"))
            desc = clean_text(p.get("description"))
            total_count += 1

            if is_duplicate_problem(conn, cid, cat, desc):
                logger.info(f"[DEDUP] {cid} {cat}: повтор")
                record_problem(conn, cid, emp, ct, cat, desc)
                continue

            record_problem(conn, cid, emp, ct, cat, desc)
            new_problems.append(p)

        if new_problems:
            fresh = dict(issue)
            fresh["problems"] = new_problems
            fresh_issues.append(fresh)

    conn.commit()
    return fresh_issues, total_count


def run_ai_queue() -> None:
    config.validate()

    now_msk = datetime.now(MoscowTZ)
    period = {
        "report_start_msk": now_msk - timedelta(hours=6),
        "report_end_msk": now_msk,
        "analysis_date": now_msk.date(),
        "period_mode": "ai_queue",
    }
    drain_all_requested = _env_flag("AI_QUEUE_DRAIN_ALL")
    is_night_window = _is_night_ai_window(now_msk)
    include_low_priority = drain_all_requested or is_night_window
    default_limit = AI_QUEUE_NIGHT_LIMIT if include_low_priority else AI_QUEUE_DAY_LIMIT
    queue_limit = _int_env("AI_QUEUE_LIMIT", default_limit)
    if drain_all_requested:
        queue_mode = "полный по расписанию"
    elif is_night_window:
        queue_mode = "ночной полный"
    else:
        queue_mode = "дневной P1/P2"

    logger.info("=" * 60)
    logger.info("STAX AI Queue Analyzer запущен")
    logger.info(f"Режим очереди: {queue_mode}")
    logger.info(f"Лимит диалогов за запуск: {queue_limit}")

    conn = get_connection()
    init_db(conn)
    run_id = record_run_start(conn, period["report_start_msk"], period["report_end_msk"])
    conn.commit()

    before_counts = get_ai_queue_counts(conn)
    rows = fetch_ai_queue_batch(conn, queue_limit, include_low_priority=include_low_priority)
    logger.info(
        "AI очередь до запуска: "
        f"total={before_counts['total']}, P1={before_counts.get('P1', 0)}, "
        f"P2={before_counts.get('P2', 0)}, P3={before_counts.get('P3', 0)}"
    )
    logger.info(f"Взято из очереди: {len(rows)}")

    if not rows:
        record_run_finish(conn, run_id, 0, 0, 0, "ok")
        conn.commit()
        conn.close()
        logger.info("AI очередь пуста, Telegram-отчёт не отправляю")
        return

    candidates = []
    row_by_key = {}
    for row in rows:
        payload = row["payload"]
        payload["analysis_date"] = row.get("analysis_date")
        payload["ai_candidate_priority"] = row.get("priority") or "P3"
        payload["ai_candidate_reason"] = row.get("reason") or "AI queue"
        candidates.append(payload)
        key = (payload.get("conversation_id"), payload.get("last_message_key", ""))
        row_by_key[key] = row["id"]

    ai_issues, queue_ai_stats = analyze_with_ai(candidates)
    processed_keys = {
        (item.get("conversation_id"), item.get("last_message_key", ""))
        for item in queue_ai_stats.get("processed_keys", [])
    }
    processed_ids = [row_by_key[key] for key in processed_keys if key in row_by_key]
    pending_ids = [row["id"] for row in rows if row["id"] not in set(processed_ids)]
    mark_ai_queue_processed(conn, processed_ids)
    if pending_ids and queue_ai_stats.get("errors"):
        mark_ai_queue_attempted(conn, pending_ids, "AI batch was not processed")

    fresh_issues, total_count = dedup_and_record(conn, ai_issues)
    issues_by_report_date: dict[date, list] = {}
    for issue in fresh_issues:
        report_date = _coerce_date(issue.get("analysis_date"), period["analysis_date"])
        issues_by_report_date.setdefault(report_date, []).append(issue)
    stored_report_items = 0
    for report_date, issues in issues_by_report_date.items():
        stored_report_items += store_ai_quality_report_items(conn, report_date, issues)
    after_counts = get_ai_queue_counts(conn)
    stats = ai_stats()
    run_status = "partial" if len(processed_ids) < len(rows) else "ok"
    record_run_finish(conn, run_id, total_count, stats["calls"], stats["failures"], run_status)
    conn.commit()
    weekly_top = get_weekly_top_offenders(conn, top_n=3)
    conn.close()

    analysis_stats = {
        "ai_candidates": len(rows),
        "ai_processed": len(processed_ids),
        "ai_errors": queue_ai_stats.get("errors", 0),
        "ai_skipped_low_priority": queue_ai_stats.get("skipped_low_priority", 0),
        "ai_queue_total": after_counts["total"],
        "ai_queue_p1": after_counts.get("P1", 0),
        "ai_queue_p2": after_counts.get("P2", 0),
        "ai_queue_p3": after_counts.get("P3", 0),
        "ai_mode": "queue_worker",
        "ai_report_items_stored": stored_report_items,
    }
    report = format_report(
        fresh_issues,
        total_count,
        period,
        run_status,
        weekly_top,
        analysis_stats,
        title="🤖 STAX: Качество общения",
    )
    logger.info(report)
    additional_report = format_additional_report(fresh_issues)
    if _env_flag("AI_QUEUE_SEND_REPORT"):
        send_telegram_messages([report, additional_report])
    else:
        logger.info("AI очередь обработана без Telegram-отчёта; находки сохранены для утреннего отчёта")
    logger.info("AI очередь обработана ✓")


def run_reset_ai_queues() -> None:
    if not config.DATABASE_URL:
        raise EnvironmentError("Отсутствует DATABASE_URL")
    if clean_text(os.getenv("RESET_CONFIRM")) != "RESET":
        raise EnvironmentError("Для сброса AI-очередей нужно передать RESET_CONFIRM=RESET")

    reset_report_items = _env_flag("RESET_AI_REPORT_ITEMS")
    logger.info("=" * 60)
    logger.info("STAX AI Queue Reset запущен")
    logger.info(f"Сброс pending AI report items: {reset_report_items}")

    conn = get_connection()
    init_db(conn)
    result = reset_ai_queues(conn, reset_report_items=reset_report_items)
    conn.commit()
    conn.close()

    logger.info(
        "AI очередь сброшена: "
        f"pending до={result['queue_pending_before']}, "
        f"закрыто={result['queue_reset']}, "
        f"pending после={result['queue_pending_after']}"
    )
    logger.info(
        "AI report items: "
        f"pending до={result['report_items_pending_before']}, "
        f"закрыто={result['report_items_reset']}, "
        f"pending после={result['report_items_pending_after']}"
    )
    logger.info("Сброс AI-очередей выполнен ✓")


def run_ai_quality_report() -> None:
    config.validate()

    now_msk = datetime.now(MoscowTZ)
    report_date = _date_env("AI_REPORT_DATE", (now_msk - timedelta(days=1)).date())
    period = _ai_report_period(report_date)

    logger.info("=" * 60)
    logger.info(f"STAX AI Quality Report: дата отчёта {report_date}")

    conn = get_connection()
    init_db(conn)
    run_id = record_run_start(conn, period["report_start_msk"], period["report_end_msk"])
    conn.commit()

    item_ids, issues = fetch_pending_ai_quality_report_items(conn, report_date, include_older=True)
    queue_counts = get_ai_queue_counts(conn, max_analysis_date=report_date)
    weekly_top = get_weekly_top_offenders(conn, top_n=3)
    run_status = "partial" if queue_counts["total"] else "ok"
    visible_issues = filter_critical_issues(issues)

    analysis_stats = {
        "ai_candidates": len(visible_issues),
        "ai_processed": len(visible_issues),
        "ai_queue_total": queue_counts["total"],
        "ai_queue_p1": queue_counts.get("P1", 0),
        "ai_queue_p2": queue_counts.get("P2", 0),
        "ai_queue_p3": queue_counts.get("P3", 0),
        "ai_mode": "daily_quality_report",
    }
    total_count = _problem_count(visible_issues)
    report = format_report(
        visible_issues,
        total_count,
        period,
        run_status,
        weekly_top,
        analysis_stats,
        title="🤖 STAX: AI-проверка качества",
    )
    additional_report = format_additional_report(issues)
    send_telegram_messages([report, additional_report])
    mark_ai_quality_report_items_reported(conn, item_ids)
    record_run_finish(conn, run_id, total_count, 0, 0, run_status)
    conn.commit()
    conn.close()
    logger.info("AI-отчёт качества отправлен ✓")


def run() -> None:
    run_mode = (os.getenv("RUN_MODE") or "code").strip().lower()
    if run_mode in {"reset_ai_queue", "reset_ai_queues"}:
        run_reset_ai_queues()
        return

    config.validate()

    if run_mode in {"ai", "ai_queue", "quality"}:
        run_ai_queue()
        return
    if run_mode in {"ai_report", "quality_report"}:
        run_ai_quality_report()
        return

    if run_mode == "code":
        period = get_rolling_24h_period_timestamps(schedule_cron=os.getenv("GITHUB_EVENT_SCHEDULE"))
    else:
        period = get_period_timestamps(schedule_cron=os.getenv("GITHUB_EVENT_SCHEDULE"))
    full_ai_scan = _env_flag("AI_FULL_SCAN")
    run_ai_now = run_mode in {"all", "legacy"} or full_ai_scan
    queue_all_ai_candidates = not run_ai_now
    ignore_ai_cache = _env_flag("AI_IGNORE_PROCESSED_CACHE") or full_ai_scan
    logger.info("=" * 60)
    logger.info("STAX Analyzer запущен")
    logger.info(f"Период МСК: {period['report_start_msk']} → {period['report_end_msk']}")
    logger.info(f"Режим периода: {period.get('period_mode')} / дата анализа: {period.get('analysis_date')}")
    logger.info(f"Режим запуска: {run_mode}")
    if full_ai_scan:
        logger.info("AI режим: полный ручной прогон, предфильтр отключён")
    if not run_ai_now:
        logger.info("AI режим: диалоги ставятся в очередь, непосредственный AI-анализ отключён")
    if ignore_ai_cache:
        logger.info("AI cache: отключён для этого запуска")
    logger.info(f"Confidence threshold: {CONFIDENCE_THRESHOLD}, Dedup window: {DEDUP_WINDOW_DAYS}д")

    conn = get_connection()
    init_db(conn)
    run_id = record_run_start(conn, period["report_start_msk"], period["report_end_msk"])
    conn.commit()

    all_issues: list = []
    employee_totals: dict = {}
    analysis_totals = {
        "loaded": 0,
        "sent_to_ai": 0,
        "skipped_by_filter": 0,
        "ai_candidates": 0,
        "ai_processed": 0,
        "ai_skipped_low_priority": 0,
        "ai_errors": 0,
        "ai_rate_limited": False,
        "ai_skipped_already_processed": 0,
        "ai_queued": 0,
        "ai_queue_total": 0,
        "ai_mode": "queued" if not run_ai_now else "inline",
        "return_requests_checked": 0,
        "return_without_retention_found": 0,
        "full_ai_scan": full_ai_scan,
        "ignore_ai_cache": ignore_ai_cache,
        "dispatcher_sla_checked": 0,
        "dispatcher_sla_found": 0,
        "slow_responses": [],
        "return_task_cards_loaded": 0,
        "return_task_cards_matched": 0,
        "return_task_cards_unmatched": 0,
        "return_task_retention_found": 0,
        "return_task_updates_seen": 0,
        "return_task_fetch_error": 0,
        "source_breakdown": [],
    }
    ai_processed_records: list[dict] = []
    ai_queue_records: list[dict] = []
    return_task_offset_key = f"telegram_return_tasks_offset:{RETURN_TASKS_CHAT_ID}"
    return_task_next_offset = None
    return_tasks: list[dict] = []

    if RETURN_TASKS_CHAT_ID:
        current_offset = _optional_int(get_integration_state(conn, return_task_offset_key))
        return_tasks, return_task_next_offset, return_task_fetch_stats = fetch_return_tasks_from_updates(
            TELEGRAM_BOT_TOKEN,
            RETURN_TASKS_CHAT_ID,
            current_offset,
            RETURN_TASKS_UPDATES_LIMIT,
            period,
        )
        analysis_totals["return_task_cards_loaded"] = len(return_tasks)
        analysis_totals["return_task_updates_seen"] = int(return_task_fetch_stats.get("return_task_updates_seen") or 0)
        analysis_totals["return_task_fetch_error"] = int(return_task_fetch_stats.get("return_task_fetch_error") or 0)
        logger.info(
            "Карточки сдачи из Telegram: "
            f"{len(return_tasks)} карточек, updates={analysis_totals['return_task_updates_seen']}"
        )

    def merge_analysis_stats(stats: dict) -> None:
        for key in (
            "loaded", "sent_to_ai", "skipped_by_filter", "ai_candidates",
            "ai_processed", "ai_skipped_low_priority", "ai_errors",
                "ai_skipped_already_processed", "return_requests_checked",
                "return_without_retention_found", "dispatcher_sla_checked",
                "dispatcher_sla_found", "return_task_cards_matched",
                "return_task_cards_unmatched", "return_task_retention_found",
        ):
            analysis_totals[key] += int(stats.get(key) or 0)
        analysis_totals["ai_queued"] += int(stats.get("queued_for_ai") or 0)
        analysis_totals["slow_responses"].extend(stats.get("slow_responses") or [])
        analysis_totals["ai_rate_limited"] = (
            analysis_totals["ai_rate_limited"] or bool(stats.get("ai_rate_limited"))
        )
        if stats.get("source_name"):
            analysis_totals["source_breakdown"].append({
                "source_name": stats.get("source_name"),
                "loaded": int(stats.get("loaded") or 0),
                "sent_to_ai": int(stats.get("sent_to_ai") or 0),
                "ai_processed": int(stats.get("ai_processed") or 0),
                "problems": int(stats.get("problems") or 0),
                "skipped_by_filter": int(stats.get("skipped_by_filter") or 0),
                "ai_skipped_already_processed": int(stats.get("ai_skipped_already_processed") or 0),
                "queued_for_ai": int(stats.get("queued_for_ai") or 0),
                "return_requests_checked": int(stats.get("return_requests_checked") or 0),
                "return_without_retention_found": int(stats.get("return_without_retention_found") or 0),
                "dispatcher_sla_checked": int(stats.get("dispatcher_sla_checked") or 0),
                "dispatcher_sla_found": int(stats.get("dispatcher_sla_found") or 0),
                "return_task_cards_matched": int(stats.get("return_task_cards_matched") or 0),
                "return_task_cards_unmatched": int(stats.get("return_task_cards_unmatched") or 0),
                "return_task_retention_found": int(stats.get("return_task_retention_found") or 0),
            })

    def processed_keys_for(source: str, source_scope: str) -> set[tuple[str, str]]:
        nonlocal conn
        if ignore_ai_cache:
            return set()
        try:
            return get_ai_processed_conversation_keys(conn, period["analysis_date"], source, source_scope)
        except Exception as exc:
            logger.warning(f"[DB] не удалось прочитать AI processed cache, переподключаюсь: {exc}")
            try:
                conn.close()
            except Exception:
                pass
            conn = get_connection()
            return get_ai_processed_conversation_keys(conn, period["analysis_date"], source, source_scope)

    def collect_processed_records(source: str, source_scope: str, stats: dict) -> None:
        for item in stats.get("ai_processed_keys", []) or []:
            ai_processed_records.append({
                "source": source,
                "source_scope": source_scope,
                "conversation_id": item.get("conversation_id"),
                "last_message_key": item.get("last_message_key"),
            })
        ai_queue_records.extend(stats.get("ai_queue_candidates") or [])

    def add_stats(chat_type: str, dialogs_count: int, issues: list) -> None:
        per_emp: dict = {}
        for issue in issues:
            emp = clean_text(issue.get("employee")) or "Без ответа"
            per_emp[emp] = per_emp.get(emp, 0) + len(issue.get("problems", []))
        for emp, cnt in per_emp.items():
            key = (emp, chat_type)
            employee_totals.setdefault(key, {"total_dialogs": 0, "problems_count": 0})
            employee_totals[key]["problems_count"] += cnt
        key_all = ("_all_", chat_type)
        employee_totals.setdefault(key_all, {"total_dialogs": 0, "problems_count": 0})
        employee_totals[key_all]["total_dialogs"] += dialogs_count

    # ── 1. Telegram ───────────────────────────────────────────────────────────
    for chat_type, cfg in TG_ENDPOINTS.items():
        logger.info("=" * 60)
        logger.info(f"Источник: {chat_type}")
        convs = fetch_conversations(cfg["url"], period["fetch_start_ts"], period["fetch_end_ts"])
        logger.info(f"Диалогов выгружено: {len(convs)}")
        if convs:
            source_scope = str(cfg["chat_id"])
            skip_keys = processed_keys_for("telegram", source_scope)
            issues, dc, source_stats = analyze_source(convs, chat_type=chat_type, source="telegram",
                                                      chat_id=cfg["chat_id"],
                                                      skip_ai_conversation_keys=skip_keys,
                                                      force_ai_scan=full_ai_scan,
                                                      check_dispatcher_sla=chat_type == "Диспетчеры",
                                                      sla_check_until=period["report_end_msk"],
                                                      no_reply_check_until=period["report_end_msk"],
                                                      run_ai=run_ai_now,
                                                      queue_all_ai_candidates=queue_all_ai_candidates)
            if chat_type == "Диспетчеры" and return_tasks:
                existing_return_issue_ids = {
                    clean_text(issue.get("conversation_id"))
                    for issue in issues
                    for problem in issue.get("problems", [])
                    if normalize_category(problem.get("category")) == "СДАЧА_БЕЗ_УДЕРЖАНИЯ"
                }
                task_issues, task_stats = analyze_return_tasks_for_source(
                    convs,
                    return_tasks,
                    chat_type=chat_type,
                    source="telegram",
                    chat_id=cfg["chat_id"],
                    existing_return_issue_ids=existing_return_issue_ids,
                )
                if task_issues:
                    issues.extend(task_issues)
                    source_stats["problems"] += sum(len(i.get("problems", [])) for i in task_issues)
                    source_stats["problem_dialogs"] += len(task_issues)
                source_stats["return_task_cards_matched"] = int(task_stats.get("return_task_cards_matched") or 0)
                source_stats["return_task_cards_unmatched"] = int(task_stats.get("return_task_cards_unmatched") or 0)
                source_stats["return_task_retention_found"] = int(task_stats.get("return_task_retention_found") or 0)
                logger.info(
                    "Проверка задач сдачи: "
                    f"сопоставлено {source_stats['return_task_cards_matched']}/{len(return_tasks)}, "
                    f"проблем {source_stats['return_task_retention_found']}"
                )
            merge_analysis_stats(source_stats)
            collect_processed_records("telegram", source_scope, source_stats)
            logger.info(f"Проблемных диалогов до дедупа: {len(issues)}")
            all_issues.extend(issues)
            add_stats(chat_type, dc, issues)

    # ── 2. Клиентское приложение ──────────────────────────────────────────────
    logger.info("=" * 60)
    logger.info("Источник: Клиентское приложение")
    convs = fetch_conversations(CLIENT_APP_URL, period["fetch_start_ts"], period["fetch_end_ts"])
    logger.info(f"Диалогов выгружено: {len(convs)}")
    if convs:
        source_scope = "client_app"
        skip_keys = processed_keys_for("client_app", source_scope)
        issues, dc, source_stats = analyze_source(
            convs,
            chat_type="Клиентское приложение",
            source="client_app",
            skip_ai_conversation_keys=skip_keys,
            force_ai_scan=full_ai_scan,
            no_reply_check_until=period["report_end_msk"],
            run_ai=run_ai_now,
            queue_all_ai_candidates=queue_all_ai_candidates,
        )
        merge_analysis_stats(source_stats)
        collect_processed_records("client_app", source_scope, source_stats)
        logger.info(f"Проблемных диалогов до дедупа: {len(issues)}")
        all_issues.extend(issues)
        add_stats("Клиентское приложение", dc, issues)

    # ── 3. Wazzup ─────────────────────────────────────────────────────────────
    logger.info("=" * 60)
    logger.info("Источник: Wazzup")
    channels = fetch_wazzup_channels()
    logger.info(f"Найдено каналов: {len(channels)}")
    for ch in channels:
        channel_id = str(ch.get("id", "")).strip()
        channel_title = clean_text(ch.get("title")) or channel_id
        if not channel_id:
            continue
        logger.info(f"Wazzup канал: {channel_title} ({channel_id})")
        wazzup_url = WAZZUP_MESSAGES_URL_TEMPLATE.format(channel_id=channel_id)
        convs = fetch_conversations(
            wazzup_url,
            period["fetch_start_ts"],
            period["fetch_end_ts"],
        )
        logger.info(f"Диалогов выгружено: {len(convs)}")
        if convs:
            skip_keys = processed_keys_for("wazzup", channel_id)
            issues, dc, source_stats = analyze_source(convs, chat_type=f"Wazzup: {channel_title}",
                                                      source="wazzup", channel_id=channel_id,
                                                      skip_ai_conversation_keys=skip_keys,
                                                      force_ai_scan=full_ai_scan,
                                                      no_reply_check_until=period["report_end_msk"],
                                                      run_ai=run_ai_now,
                                                      queue_all_ai_candidates=queue_all_ai_candidates)
            merge_analysis_stats(source_stats)
            collect_processed_records("wazzup", channel_id, source_stats)
            logger.info(f"Проблемных диалогов до дедупа: {len(issues)}")
            all_issues.extend(issues)
            add_stats(f"Wazzup: {channel_title}", dc, issues)

    # ── Дедуп и запись ────────────────────────────────────────────────────────
    logger.info("=" * 60)
    logger.info("Дедупликация через PostgreSQL...")
    # Переподключаемся — соединение могло упасть за время AI-анализа (>10 мин)
    try:
        conn.close()
    except Exception:
        pass
    conn = get_connection()
    record_ai_processed_dialogs(conn, period["analysis_date"], ai_processed_records)
    if ai_queue_records:
        queued_count = enqueue_ai_analysis_candidates(conn, period["analysis_date"], ai_queue_records)
        analysis_totals["ai_queued"] = queued_count
        logger.info(f"Поставлено в AI-очередь: {queued_count}")
    queue_counts = get_ai_queue_counts(conn)
    analysis_totals["ai_queue_total"] = queue_counts["total"]
    if return_task_next_offset is not None:
        set_integration_state(conn, return_task_offset_key, str(return_task_next_offset))
    fresh_issues, total_count = dedup_and_record(conn, all_issues)
    new_count = sum(len(i["problems"]) for i in fresh_issues)
    logger.info(f"Всего проблем: {total_count}, новых после дедупа: {new_count}")

    for (emp, ct), counts in employee_totals.items():
        update_employee_stats(
            conn,
            emp,
            ct,
            counts["total_dialogs"],
            counts["problems_count"],
            stats_date=period["analysis_date"],
        )

    stats = ai_stats()
    logger.info(f"AI стат: всего {stats['calls']}, упало {stats['failures']}")
    ai_incomplete = run_ai_now and analysis_totals["ai_processed"] < analysis_totals["ai_candidates"]
    if (
        stats["calls"] > 0 and (stats["failures"] / stats["calls"]) > AI_FAILURE_THRESHOLD
    ) or ai_incomplete:
        run_status = "partial"
    else:
        run_status = "ok"

    weekly_top = get_weekly_top_offenders(conn, top_n=3)
    record_run_finish(conn, run_id, total_count, stats["calls"], stats["failures"], run_status)
    conn.commit()
    conn.close()

    # ── Отчёт ─────────────────────────────────────────────────────────────────
    logger.info("=" * 60)
    if run_mode == "code" and not run_ai_now:
        no_reply_issues = filter_critical_issues(filter_issues_by_categories(fresh_issues, NO_REPLY_CATEGORIES))
        code_issues = filter_critical_issues(filter_issues_by_categories(fresh_issues, CODE_SERVICE_CATEGORIES))
        reports = []
        no_reply_report = ""
        if no_reply_issues:
            no_reply_report = format_report(
                no_reply_issues,
                _problem_count(no_reply_issues),
                period,
                run_status,
                weekly_top,
                None,
                title="📭 STAX: Нет ответа",
            )
            reports.append(no_reply_report)
            extra = format_additional_report(no_reply_issues)
            if extra:
                reports.append(extra)

        code_report = ""
        if (
            code_issues
            or analysis_totals["ai_queued"]
            or analysis_totals["ai_queue_total"]
            or analysis_totals["return_task_cards_loaded"]
            or analysis_totals["loaded"]
        ):
            code_report = format_report(
                code_issues,
                _problem_count(code_issues),
                period,
                run_status,
                weekly_top,
                analysis_totals,
                title="🧰 STAX: Кодовые проверки",
            )
            reports.append(code_report)
            extra = format_additional_report(code_issues)
            if extra:
                reports.append(extra)
    else:
        visible_issues = filter_critical_issues(fresh_issues)
        report = format_report(
            visible_issues,
            _problem_count(visible_issues),
            period,
            run_status,
            weekly_top,
            analysis_totals,
        )
        reports = [report]
        additional_report = format_additional_report(visible_issues)
        if additional_report:
            reports.append(additional_report)

    for report in reports:
        logger.info(report)
    sla_report = ""
    if analysis_totals["dispatcher_sla_checked"]:
        sla_report = format_slow_responses_text_report(period, analysis_totals["slow_responses"])
        logger.info(sla_report)
        logger.info(json.dumps(
            slow_responses_json_report(analysis_totals["slow_responses"]),
            ensure_ascii=False,
        ))
    reports.append(sla_report)
    send_telegram_messages(reports)
    logger.info("Готово ✓")


if __name__ == "__main__":
    run()
