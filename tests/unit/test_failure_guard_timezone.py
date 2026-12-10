"""守卫文件时区健壮性测试。

背景：
  logs/task-failure-guard.json 是可以直接手工编辑的运维文件。
  如果里面的 paused_until 没有时区偏移（例如用编辑器改过、或来自旧版本），
  naive 与 aware 的 datetime 直接比较会抛 TypeError，
  导致整个任务启动接口 500 —— 必须保证任何格式都能安全解析。

注意：
  夹具里的 paused_until 一律**相对当前时间**生成。写死绝对时间戳的用例会随时间
  腐坏：暂停时间一旦落到过去，``should_skip_start`` 就返回 ``not_paused``，
  断言 ``skip is True`` 必然失败，而失败原因和时区逻辑毫无关系。
"""

import json
from datetime import datetime, timedelta, timezone

from src.failure_guard import FailureGuard, _now


def _future_iso(tz_name: str, *, hours: int = 2, aware: bool = True) -> str:
    """按守卫自己的时钟生成一个尚未到期的 paused_until。

    用 ``_now(tz_name)`` 而不是 ``datetime.now()``，这样即使本机时区与守卫时区
    （``TASK_FAILURE_TZ``，默认 Asia/Shanghai）不同，用例也不会误判过期。
    """
    moment = _now(tz_name) + timedelta(hours=hours)
    return (moment if aware else moment.replace(tzinfo=None)).isoformat()


def _past_iso(tz_name: str, *, hours: int = 1, aware: bool = True) -> str:
    moment = _now(tz_name) - timedelta(hours=hours)
    return (moment if aware else moment.replace(tzinfo=None)).isoformat()


def _write_guard(path, task_key, paused_until_value):
    payload = {
        "version": 1,
        "tasks": {
            task_key: {
                "consecutive_failures": 3,
                "cookie_mtime": None,
                "cookie_path": None,
                "last_failure_at": "2026-11-09T10:00:00+08:00",
                "last_failure_reason": "baxia-dialog",
                "paused_until": paused_until_value,
            }
        },
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_naive_paused_until_does_not_crash_with_aware_now(tmp_path):
    """守卫文件里是无时区字符串时，不能因为比较而抛 TypeError。"""
    guard_file = tmp_path / "task-failure-guard.json"
    guard = FailureGuard(path=str(guard_file))
    _write_guard(guard_file, "任务A", _future_iso(guard.tz_name, aware=False))

    decision = guard.should_skip_start("任务A")
    assert decision.skip is True
    assert decision.reason == "baxia-dialog"
    assert decision.consecutive_failures == 3


def test_aware_paused_until_still_works(tmp_path):
    """带时区的正常格式行为不变。"""
    guard_file = tmp_path / "task-failure-guard.json"
    guard = FailureGuard(path=str(guard_file))
    _write_guard(guard_file, "任务B", _future_iso(guard.tz_name, aware=True))

    decision = guard.should_skip_start("任务B")
    assert decision.skip is True
    assert decision.paused_until is not None


def test_expired_naive_paused_until_allows_start(tmp_path):
    """已过期且无时区的时间应当放行，而不是崩掉。"""
    guard_file = tmp_path / "task-failure-guard.json"
    guard = FailureGuard(path=str(guard_file))
    _write_guard(guard_file, "任务C", _past_iso(guard.tz_name, aware=False))

    decision = guard.should_skip_start("任务C")
    assert decision.skip is False


def test_expired_aware_paused_until_allows_start(tmp_path):
    """已过期且带时区的时间同样放行，与无时区格式行为一致。"""
    guard_file = tmp_path / "task-failure-guard.json"
    guard = FailureGuard(path=str(guard_file))
    _write_guard(guard_file, "任务C2", _past_iso(guard.tz_name, aware=True))

    decision = guard.should_skip_start("任务C2")
    assert decision.skip is False


def test_record_failure_with_naive_existing_entry_does_not_crash(tmp_path):
    """已有条目是无时区格式时，再次记录失败也不能崩。"""
    guard_file = tmp_path / "task-failure-guard.json"
    guard = FailureGuard(path=str(guard_file))
    _write_guard(guard_file, "任务D", _future_iso(guard.tz_name, aware=False))

    result = guard.record_failure("任务D", "baxia-dialog")
    assert result["consecutive_failures"] == 4


def test_align_timezone_keeps_matching_awareness():
    aware = datetime(2026, 11, 10, 8, 30, tzinfo=timezone(timedelta(hours=8)))
    naive = datetime(2026, 11, 10, 8, 30)

    aligned = FailureGuard._align_timezone(naive, aware)
    assert aligned is not None
    assert aligned.tzinfo is not None
    assert aligned == aware

    aligned_back = FailureGuard._align_timezone(aware, naive)
    assert aligned_back is not None
    assert aligned_back.tzinfo is None

    assert FailureGuard._align_timezone(None, aware) is None
