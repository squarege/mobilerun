"""Headless scheduled workflow execution, 3-stage morning broker inspection, and external notifier."""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import logging
import os
import re
import signal
import socket
import sys
import time
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from zoneinfo import ZoneInfo

import yaml
from filelock import FileLock, Timeout

from mobilerun.workflow.audit_report import build_merged_audit_row, generate_audit_report
from mobilerun.workflow.registry import WorkflowRegistry
from mobilerun.workflow.run_paths import BROKER_WORKFLOW_ID, INSPECTION_TZ

logger = logging.getLogger(__name__)

DEFAULT_SCHEDULES_PATH = Path("config/schedules.yaml")
DEFAULT_PROFILES_PATH = Path("config/broker_profiles.yaml")
DEFAULT_TIMEZONE = "Asia/Shanghai"

CALENDAR_KINDS = ("cn_trading_day", "daily", "weekday", "sunday")
SCHEDULE_KINDS = ("staged_broker_inspection", "workflow")

# The daemon retries an unfinished slot every second; without throttling an offline
# device turns into hundreds of identical alert pushes. Send the first failure, any
# change of reason, then at most one reminder per this many seconds.
DEFAULT_PREFLIGHT_ALERT_THROTTLE_S = 300.0
# Notification dispatch is a side channel; a blocked push endpoint must never
# freeze the scheduler event loop and delay device recovery or stage runs.
DEFAULT_NOTIFIER_TIMEOUT_S = 30.0
# The all-clear goes out while a stage is waiting to start, and the push script has no time limit of its own.
RECOVERY_NOTICE_MAX_S = 3.0

_SAFE_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?$")

# Statutory China A-share weekday market closures (weekends are always closed for A-shares).
# Operators can always override individual dates via `exclude_dates` / `include_dates` in schedules.yaml.
CN_MARKET_HOLIDAYS: frozenset[str] = frozenset(
    {
        # 2025
        "2025-01-01",
        "2025-01-28",
        "2025-01-29",
        "2025-01-30",
        "2025-01-31",
        "2025-02-03",
        "2025-02-04",
        "2025-04-04",
        "2025-05-01",
        "2025-05-02",
        "2025-05-05",
        "2025-06-02",
        "2025-10-01",
        "2025-10-02",
        "2025-10-03",
        "2025-10-06",
        "2025-10-07",
        "2025-10-08",
        # 2026
        "2026-01-01",
        "2026-01-02",
        "2026-02-16",
        "2026-02-17",
        "2026-02-18",
        "2026-02-19",
        "2026-02-20",
        "2026-02-23",
        "2026-04-06",
        "2026-05-01",
        "2026-05-04",
        "2026-05-05",
        "2026-06-19",
        "2026-09-25",
        "2026-10-01",
        "2026-10-02",
        "2026-10-05",
        "2026-10-06",
        "2026-10-07",
        # 2027
        "2027-01-01",
        "2027-02-05",
        "2027-02-08",
        "2027-02-09",
        "2027-02-10",
        "2027-02-11",
        "2027-04-05",
        "2027-05-03",
        "2027-05-04",
        "2027-05-05",
        "2027-06-09",
        "2027-09-15",
        "2027-10-01",
        "2027-10-04",
        "2027-10-05",
        "2027-10-06",
        "2027-10-07",
    }
)


def get_timezone(tz_name: str = DEFAULT_TIMEZONE):
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return INSPECTION_TZ


def parse_hms(value: str) -> dt_time:
    raw = str(value or "").strip()
    match = _TIME_RE.fullmatch(raw)
    if not match:
        raise ValueError(f"Invalid time format {value!r}; expected HH:MM or HH:MM:SS")
    return dt_time(int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def format_hms(value: str) -> str:
    parsed = parse_hms(value)
    return parsed.strftime("%H:%M:%S")


def is_cn_trading_day(day: date) -> bool:
    if day.weekday() >= 5:
        return False
    iso = day.isoformat()
    if iso in CN_MARKET_HOLIDAYS:
        return False
    try:
        import chinese_calendar  # type: ignore[import-not-found]

        if chinese_calendar.is_holiday(day):
            return False
    except Exception:
        pass
    return True


def is_calendar_match(day: date, schedule: dict[str, Any]) -> tuple[bool, str]:
    iso = day.isoformat()
    includes = set(schedule.get("include_dates") or [])
    excludes = set(schedule.get("exclude_dates") or [])
    if iso in excludes:
        return False, f"{iso} 在 exclude_dates 中"
    if iso in includes:
        return True, f"{iso} 在 include_dates 中"
    cal = str(schedule.get("calendar") or "cn_trading_day")
    if cal == "daily":
        return True, "daily"
    if cal == "weekday":
        return (day.weekday() < 5, "weekday")
    if cal == "sunday":
        return (day.weekday() == 6, "sunday")
    if cal == "cn_trading_day":
        ok = is_cn_trading_day(day)
        return ok, "cn_trading_day" if ok else f"{iso} 非 A 股交易日"
    raise ValueError(f"Unsupported calendar: {cal!r}")


def next_scheduled_day(schedule: dict[str, Any], from_day: date, *, max_days: int = 366) -> Optional[str]:
    for offset in range(max_days):
        candidate = from_day + timedelta(days=offset)
        ok, _ = is_calendar_match(candidate, schedule)
        if ok:
            return candidate.isoformat()
    return None


def next_pending_day(
    schedule: dict[str, Any],
    from_day: date,
    completed_slots: Optional[dict[str, Any]] = None,
    *,
    max_days: int = 366,
) -> Optional[str]:
    """Next day the schedule will actually run, skipping today when today is already done.

    next_scheduled_day() includes from_day itself, so once today's run has completed it
    still reports today. This helper uses the terminal slot (verify for the staged broker
    inspection, workflow otherwise) to tell whether today still has a pending run.
    """
    day_iso = from_day.isoformat()
    kind = schedule.get("kind")
    terminal = f"{day_iso}:verify" if kind == "staged_broker_inspection" else f"{day_iso}:workflow"
    ok, _ = is_calendar_match(from_day, schedule)
    if ok and terminal not in (completed_slots or {}):
        return day_iso
    return next_scheduled_day(schedule, from_day + timedelta(days=1), max_days=max_days)


def default_schedules_config() -> dict[str, Any]:
    return {
        "timezone": DEFAULT_TIMEZONE,
        "profile_path": str(DEFAULT_PROFILES_PATH),
        "notifier": {
            "enabled": False,
            "module_path": "",
            "summary_groups": [],
            "alert_groups": [],
            "users": [],
            "proxy": "",
            "timeout_s": DEFAULT_NOTIFIER_TIMEOUT_S,
        },
        "schedules": [],
    }


def _validate_date_list(values: Any, field: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError(f"{field} must be a list of YYYY-MM-DD strings")
    cleaned: list[str] = []
    for item in values:
        text = str(item).strip()
        if not text:
            continue
        if not _DATE_RE.fullmatch(text):
            raise ValueError(f"{field} contains invalid date {text!r}")
        cleaned.append(text)
    return list(dict.fromkeys(cleaned))


def validate_schedules_config(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("schedules config must be a mapping")
    tz_name = str(raw.get("timezone") or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    profile_path = str(raw.get("profile_path") or DEFAULT_PROFILES_PATH).strip() or str(
        DEFAULT_PROFILES_PATH
    )
    raw_notifier = raw.get("notifier") or {}
    if not isinstance(raw_notifier, dict):
        raise ValueError("notifier must be a mapping")
    notifier = {
        "enabled": bool(raw_notifier.get("enabled", False)),
        "module_path": str(raw_notifier.get("module_path") or "").strip(),
        "summary_groups": [
            str(g).strip() for g in (raw_notifier.get("summary_groups") or []) if str(g).strip()
        ],
        "alert_groups": [
            str(g).strip() for g in (raw_notifier.get("alert_groups") or []) if str(g).strip()
        ],
        "users": [str(u).strip() for u in (raw_notifier.get("users") or []) if str(u).strip()],
        "alert_users": [
            str(u).strip() for u in (raw_notifier.get("alert_users") or []) if str(u).strip()
        ],
        "proxy": str(raw_notifier.get("proxy") or "").strip(),
        "timeout_s": _notifier_timeout(raw_notifier.get("timeout_s")),
    }

    raw_schedules = raw.get("schedules")
    if raw_schedules is None:
        raw_schedules = []
    if not isinstance(raw_schedules, list):
        raise ValueError("schedules must be a list")

    seen_ids: set[str] = set()
    schedules: list[dict[str, Any]] = []
    for item in raw_schedules:
        if not isinstance(item, dict):
            raise ValueError("each schedule entry must be a mapping")
        sid = str(item.get("id") or "").strip()
        if not _SAFE_ID.fullmatch(sid):
            raise ValueError(f"Invalid schedule id: {sid!r}")
        if sid in seen_ids:
            raise ValueError(f"Duplicate schedule id: {sid!r}")
        seen_ids.add(sid)

        kind = str(item.get("kind") or "staged_broker_inspection").strip()
        if kind not in SCHEDULE_KINDS:
            raise ValueError(f"Schedule {sid}: unsupported kind {kind!r}")
        calendar = str(item.get("calendar") or "cn_trading_day").strip()
        if calendar not in CALENDAR_KINDS:
            raise ValueError(f"Schedule {sid}: unsupported calendar {calendar!r}")

        preflight_raw = item.get("preflight") or {}
        safety_raw = item.get("safety") or {}
        raw_throttle = preflight_raw.get("alert_throttle_s", DEFAULT_PREFLIGHT_ALERT_THROTTLE_S)
        try:
            alert_throttle_s = max(0.0, float(raw_throttle))
        except (TypeError, ValueError):
            raise ValueError(
                f"Schedule {sid}: preflight.alert_throttle_s must be a number of seconds"
            ) from None
        normalized: dict[str, Any] = {
            "id": sid,
            "name": str(item.get("name") or sid).strip() or sid,
            "enabled": bool(item.get("enabled", True)),
            "kind": kind,
            "device": str(item.get("device") or "").strip(),
            "calendar": calendar,
            "exclude_dates": _validate_date_list(item.get("exclude_dates"), f"{sid}.exclude_dates"),
            "include_dates": _validate_date_list(item.get("include_dates"), f"{sid}.include_dates"),
            "preflight": {
                "doctor": bool(preflight_raw.get("doctor", True)),
                "auto_recover_portal": bool(preflight_raw.get("auto_recover_portal", True)),
                "wake_screen": bool(preflight_raw.get("wake_screen", True)),
                "alert_throttle_s": alert_throttle_s,
            },
            "safety": {
                "only_active_version": bool(safety_raw.get("only_active_version", True)),
                "pause_on_unknown_outcome": bool(safety_raw.get("pause_on_unknown_outcome", True)),
            },
        }

        if kind == "staged_broker_inspection":
            brokers = [str(b).strip() for b in (item.get("brokers") or []) if str(b).strip()]
            stages_raw = item.get("stages") or {}
            if not isinstance(stages_raw, dict):
                raise ValueError(f"Schedule {sid}: stages must be a mapping")
            place_raw = stages_raw.get("place") or {}
            cancel_raw = stages_raw.get("cancel") or {}
            verify_raw = stages_raw.get("verify") or {}

            place = {
                "time": format_hms(place_raw.get("time") or "08:40:00"),
                "cutoff": format_hms(place_raw.get("cutoff") or "09:13:30"),
                "workflow_id": str(place_raw.get("workflow_id") or "broker-morning-place").strip(),
                "on_divergence": str(place_raw.get("on_divergence") or "recover").strip(),
                "per_broker_timeout_s": max(
                    15, int(place_raw.get("per_broker_timeout_s", 150))
                ),
            }
            cancel = {
                "prewarm_time": (
                    format_hms(cancel_raw["prewarm_time"])
                    if str(cancel_raw.get("prewarm_time") or "").strip()
                    else ""
                ),
                "time": format_hms(cancel_raw.get("time") or "09:15:05"),
                "cutoff": format_hms(cancel_raw.get("cutoff") or "09:19:45"),
                "workflow_id": str(
                    cancel_raw.get("workflow_id") or "broker-morning-cancel"
                ).strip(),
                "on_divergence": str(cancel_raw.get("on_divergence") or "stop").strip(),
                "per_broker_timeout_s": max(
                    10, int(cancel_raw.get("per_broker_timeout_s", 40))
                ),
                "defer_unready_once": bool(cancel_raw.get("defer_unready_once", True)),
            }
            verify = {
                "time": format_hms(verify_raw.get("time") or "09:20:30"),
                "run_after_cancel": bool(verify_raw.get("run_after_cancel", True)),
                "workflow_id": str(
                    verify_raw.get("workflow_id") or "broker-morning-verify"
                ).strip(),
                "on_divergence": str(verify_raw.get("on_divergence") or "recover").strip(),
                "per_broker_timeout_s": max(
                    15, int(verify_raw.get("per_broker_timeout_s", 120))
                ),
            }
            if parse_hms(place["time"]) >= parse_hms(place["cutoff"]):
                raise ValueError(f"Schedule {sid}: place.time must be earlier than place.cutoff")
            if parse_hms(cancel["time"]) >= parse_hms(cancel["cutoff"]):
                raise ValueError(f"Schedule {sid}: cancel.time must be earlier than cancel.cutoff")
            if cancel["prewarm_time"] and parse_hms(cancel["prewarm_time"]) >= parse_hms(
                cancel["time"]
            ):
                raise ValueError(
                    f"Schedule {sid}: cancel.prewarm_time must be earlier than cancel.time"
                )
            stages = {"place": place, "cancel": cancel, "verify": verify}
            # Optional Stage 0: log every broker in (keep-online 3h) so later stages switch without a password.
            login_raw = stages_raw.get("login")
            if isinstance(login_raw, dict):
                login = {
                    "time": format_hms(login_raw.get("time") or "08:30:00"),
                    # Never let a slow login pass delay Stage 1.
                    "cutoff": format_hms(login_raw.get("cutoff") or place["time"]),
                    "workflow_id": str(login_raw.get("workflow_id") or "broker-morning-login").strip(),
                    "on_divergence": str(login_raw.get("on_divergence") or "stop").strip(),
                    "per_broker_timeout_s": max(15, int(login_raw.get("per_broker_timeout_s", 60))),
                }
                if not parse_hms(login["time"]) < parse_hms(login["cutoff"]) <= parse_hms(place["time"]):
                    raise ValueError(f"Schedule {sid}: need login.time < login.cutoff <= place.time")
                stages = {"login": login, **stages}
            for stage_name, stage_cfg in stages.items():
                if stage_cfg["on_divergence"] not in {"stop", "recover"}:
                    raise ValueError(
                        f"Schedule {sid}.{stage_name}: invalid on_divergence {stage_cfg['on_divergence']!r}"
                    )
            normalized["brokers"] = list(dict.fromkeys(brokers))
            normalized["stages"] = stages
        else:
            normalized["time"] = format_hms(item.get("time") or "10:00:00")
            jobs_raw = item.get("jobs") or []
            if not isinstance(jobs_raw, list):
                raise ValueError(f"Schedule {sid}: jobs must be a list")
            jobs = []
            for job in jobs_raw:
                if not isinstance(job, dict):
                    raise ValueError(f"Schedule {sid}: job must be a mapping")
                wf_id = str(job.get("workflow_id") or "").strip()
                if not wf_id:
                    raise ValueError(f"Schedule {sid}: job requires workflow_id")
                div = str(job.get("on_divergence") or "stop").strip()
                if div not in {"stop", "recover"}:
                    raise ValueError(f"Schedule {sid}: invalid job on_divergence {div!r}")
                jobs.append(
                    {
                        "workflow_id": wf_id,
                        "on_divergence": div,
                        "params": dict(job.get("params") or {}),
                        "timeout_s": max(15, int(job.get("timeout_s", 300))),
                    }
                )
            normalized["jobs"] = jobs
        schedules.append(normalized)

    return {
        "timezone": tz_name,
        "profile_path": profile_path,
        "notifier": notifier,
        "schedules": schedules,
    }


def load_schedules_config(path: str | Path = DEFAULT_SCHEDULES_PATH) -> dict[str, Any]:
    cfg_path = Path(path)
    if not cfg_path.exists():
        return default_schedules_config()
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    return validate_schedules_config(raw)


def save_schedules_config(path: str | Path, data: dict[str, Any]) -> dict[str, Any]:
    validated = validate_schedules_config(data)
    cfg_path = Path(path)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cfg_path.with_suffix(".yaml.tmp")
    content = yaml.safe_dump(validated, allow_unicode=True, sort_keys=False)
    tmp.write_text(content, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, cfg_path)
    return validated


def load_broker_profiles(profile_path: str | Path = DEFAULT_PROFILES_PATH) -> dict[str, dict[str, Any]]:
    path = Path(profile_path)
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    brokers = raw.get("brokers") or {}
    return {
        str(k): dict(v)
        for k, v in brokers.items()
        if isinstance(v, dict)
    }


def list_safe_broker_profiles(profile_path: str | Path = DEFAULT_PROFILES_PATH) -> list[dict[str, str]]:
    """Return non-sensitive broker profile metadata for UI selection."""
    profiles = load_broker_profiles(profile_path)
    return [
        {
            "id": broker_id,
            "broker_name": str(profile.get("broker_name") or broker_id),
            "stock_code": str(profile.get("stock_code") or ""),
        }
        for broker_id, profile in profiles.items()
    ]


class ScheduleStore:
    """Atomic local persistence for circuit breakers, slot idempotency, batches, and heartbeat."""

    def __init__(self, workflows_root: str | Path = "workflows"):
        self.workflows_root = Path(workflows_root)
        self.root = self.workflows_root / "_schedules"
        self.batches_root = self.root / "batches"
        self.state_path = self.root / "state.json"
        self.heartbeat_path = self.root / "heartbeat.json"
        self.daemon_lock_path = self.root / "scheduler.lock"
        self._state_lock_path = self.root / "state.lock"

    def _ensure_dirs(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.batches_root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _atomic_write_json(path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def _read_json(path: Path, default: Any) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return copy.deepcopy(default)

    def read_state(self) -> dict[str, Any]:
        data = self._read_json(self.state_path, {"schedules": {}})
        if not isinstance(data.get("schedules"), dict):
            data["schedules"] = {}
        return data

    def update_schedule_state(
        self, schedule_id: str, updater: Callable[[dict[str, Any]], None]
    ) -> dict[str, Any]:
        self._ensure_dirs()
        with FileLock(str(self._state_lock_path)):
            state = self.read_state()
            entry = state["schedules"].setdefault(
                schedule_id,
                {
                    "paused_for_review": False,
                    "pause_reason": None,
                    "paused_at": None,
                    "paused_brokers": [],
                    "completed_slots": {},
                    "last_run": None,
                },
            )
            updater(entry)
            # Keep completed_slots bounded to the most recent 180 entries.
            slots = entry.get("completed_slots") or {}
            if len(slots) > 180:
                keep_keys = sorted(slots.keys())[-180:]
                entry["completed_slots"] = {k: slots[k] for k in keep_keys}
            self._atomic_write_json(self.state_path, state)
            return copy.deepcopy(entry)

    def get_schedule_state(self, schedule_id: str) -> dict[str, Any]:
        return self.read_state()["schedules"].get(
            schedule_id,
            {
                "paused_for_review": False,
                "pause_reason": None,
                "paused_at": None,
                "paused_brokers": [],
                "completed_slots": {},
                "last_run": None,
            },
        )

    def pause_schedule(
        self, schedule_id: str, reason: str, brokers: Iterable[str] = ()
    ) -> dict[str, Any]:
        broker_list = list(dict.fromkeys(str(b) for b in brokers if b))

        def _apply(entry: dict[str, Any]) -> None:
            entry["paused_for_review"] = True
            entry["pause_reason"] = reason
            entry["paused_at"] = time.time()
            existing = list(entry.get("paused_brokers") or [])
            entry["paused_brokers"] = list(dict.fromkeys([*existing, *broker_list]))

        return self.update_schedule_state(schedule_id, _apply)

    def resume_schedule(self, schedule_id: str, note: str = "") -> dict[str, Any]:
        def _apply(entry: dict[str, Any]) -> None:
            entry["paused_for_review"] = False
            entry["pause_reason"] = None
            entry["paused_at"] = None
            entry["paused_brokers"] = []
            entry["resumed_at"] = time.time()
            if note:
                entry["resume_note"] = note

        return self.update_schedule_state(schedule_id, _apply)

    def batch_path(self, schedule_id: str, day_iso: str) -> Path:
        return self.batches_root / day_iso / f"{schedule_id}.json"

    def read_batch(self, schedule_id: str, day_iso: str) -> Optional[dict[str, Any]]:
        path = self.batch_path(schedule_id, day_iso)
        if not path.is_file():
            return None
        return self._read_json(path, None)

    def write_batch(self, schedule_id: str, day_iso: str, batch: dict[str, Any]) -> Path:
        self._ensure_dirs()
        path = self.batch_path(schedule_id, day_iso)
        with FileLock(str(self._state_lock_path)):
            batch["updated_at"] = time.time()
            self._atomic_write_json(path, batch)
        return path

    def list_batches(self, schedule_id: str, *, limit: int = 14) -> list[dict[str, Any]]:
        if not self.batches_root.is_dir():
            return []
        found: list[tuple[str, Path]] = []
        for day_dir in sorted(self.batches_root.iterdir(), reverse=True):
            if not day_dir.is_dir() or not _DATE_RE.fullmatch(day_dir.name):
                continue
            candidate = day_dir / f"{schedule_id}.json"
            if candidate.is_file():
                found.append((day_dir.name, candidate))
                if len(found) >= limit:
                    break
        result: list[dict[str, Any]] = []
        for _, path in found:
            data = self._read_json(path, None)
            if isinstance(data, dict):
                result.append(data)
        return result

    def write_heartbeat(self, config_path: Path, started_at: float) -> None:
        self._ensure_dirs()
        self._atomic_write_json(
            self.heartbeat_path,
            {
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "started_at": started_at,
                "updated_at": time.time(),
                "config_path": str(config_path),
            },
        )

    def clear_heartbeat(self) -> None:
        try:
            data = self._read_json(self.heartbeat_path, {})
            if data.get("pid") == os.getpid():
                self.heartbeat_path.unlink(missing_ok=True)
        except OSError:
            pass

    def daemon_status(self) -> dict[str, Any]:
        data = self._read_json(self.heartbeat_path, None)
        if not isinstance(data, dict):
            return {"running": False, "pid": None, "updated_at": None, "started_at": None}
        updated_at = float(data.get("updated_at") or 0)
        pid = data.get("pid")
        pid_alive = False
        if isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, 0)
                pid_alive = True
            except OSError:
                pid_alive = False
        fresh = (time.time() - updated_at) < 25.0
        return {
            "running": bool(pid_alive and fresh),
            "pid": pid,
            "host": data.get("host"),
            "started_at": data.get("started_at"),
            "updated_at": updated_at,
            "config_path": data.get("config_path"),
        }


def _notifier_timeout(value: Any) -> float:
    if value is None:
        return DEFAULT_NOTIFIER_TIMEOUT_S
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("notifier.timeout_s must be a number of seconds") from exc
    if timeout < 0:
        raise ValueError("notifier.timeout_s must not be negative")
    return timeout


class ExternalNotifier:
    """Dynamically loads an out-of-repo local push module (e.g. push_pic.py) when enabled."""

    def __init__(self, config: dict[str, Any]):
        self.enabled = bool(config.get("enabled", False))
        self.module_path = str(config.get("module_path") or "").strip()
        self.summary_groups = list(config.get("summary_groups") or [])
        # alert routing is independent of summary routing: alerts go to
        # alert_groups/alert_users only (no fallback to summary_groups), so
        # exception alerts can target a person without hitting the summary group.
        self.alert_groups = list(config.get("alert_groups") or [])
        self.users = list(config.get("users") or [])
        self.alert_users = list(config.get("alert_users") or [])
        self.proxy = str(config.get("proxy") or "").strip() or os.environ.get("MOBILERUN_PUSH_PROXY", "")
        self.timeout_s = _notifier_timeout(config.get("timeout_s"))
        self._cached_module: Any = None
        self._cached_mtime: Optional[int] = None

    def _load_module(self):
        if not self.module_path:
            raise ValueError("notifier.module_path is empty")
        path = Path(self.module_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"notifier module not found: {path}")
        mtime = path.stat().st_mtime_ns
        if self._cached_module is not None and self._cached_mtime == mtime:
            return self._cached_module
        spec = importlib.util.spec_from_file_location("mobilerun_external_notifier", str(path))
        if spec is None or spec.loader is None:
            raise RuntimeError(f"unable to load notifier module: {path}")
        module = importlib.util.module_from_spec(spec)
        if self.proxy:
            # The push module reads MOBILERUN_PUSH_PROXY at import time to
            # CONNECT-tunnel its http:// targets through the sandbox proxy.
            os.environ["MOBILERUN_PUSH_PROXY"] = self.proxy
        spec.loader.exec_module(module)
        self._cached_module = module
        self._cached_mtime = mtime
        return module

    def _record_preview(self, preview_dir: Optional[Path], entry: dict[str, Any]) -> None:
        if preview_dir is None:
            return
        preview_path = preview_dir / "notification_preview.json"
        existing: list[dict[str, Any]] = []
        if preview_path.is_file():
            try:
                loaded = json.loads(preview_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    existing = loaded
            except (OSError, json.JSONDecodeError):
                pass
        existing.append(entry)
        preview_dir.mkdir(parents=True, exist_ok=True)
        preview_path.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    async def send(
        self,
        *,
        message: str,
        image_path: Optional[Path] = None,
        alert: bool = False,
        preview_dir: Optional[Path] = None,
    ) -> dict[str, Any]:
        if alert:
            groups = self.alert_groups
            users = self.alert_users
        else:
            groups = self.summary_groups
            users = self.users
        record: dict[str, Any] = {
            "ts": time.time(),
            "alert": alert,
            "enabled": self.enabled,
            "groups": groups,
            "users": users,
            "message": message,
            "image": str(image_path) if image_path else None,
            "sent": False,
        }
        if not self.enabled:
            logger.info(
                "🔕 Notifier disabled; preview recorded: %s",
                message.splitlines()[0] if message else f"<image:{Path(image_path).name if image_path else None}>",
            )
            self._record_preview(preview_dir, record)
            return record
        if not groups and not users:
            record["error"] = "no target groups or users configured"
            logger.warning("⚠️ Notifier enabled but no summary_groups/alert_groups/users configured")
            self._record_preview(preview_dir, record)
            return record

        def _dispatch() -> None:
            mod = self._load_module()
            if message and hasattr(mod, "push_msg"):
                mod.push_msg(message, users, groups)
            if image_path is not None and image_path.is_file() and hasattr(mod, "push_img"):
                mod.push_img(image_path.name, str(image_path), users, groups)

        try:
            dispatch = asyncio.to_thread(_dispatch)
            if self.timeout_s > 0:
                await asyncio.wait_for(dispatch, timeout=self.timeout_s)
            else:
                await dispatch
            record["sent"] = True
            logger.info("📣 Notification sent (alert=%s, groups=%d)", alert, len(groups))
        except asyncio.TimeoutError:
            record["error"] = (
                f"TimeoutError: notification dispatch timed out after {self.timeout_s:g}s"
            )
            logger.error("❌ Notification dispatch failed: %s", record["error"])
        except Exception as exc:
            record["error"] = f"{type(exc).__name__}: {exc}"
            logger.error("❌ Notification dispatch failed: %s", record["error"])
        self._record_preview(preview_dir, record)
        return record


async def run_device_preflight(
    device_serial: str,
    *,
    run_doctor: bool = True,
    auto_recover_portal: bool = True,
    wake_screen: bool = True,
    warm_package: Optional[str] = None,
) -> tuple[bool, list[str]]:
    """Verify device & Portal health before scheduled runs; optionally warm-launch target app."""
    notes: list[str] = []
    if not device_serial:
        return False, ["未配置执行设备 serial"]

    from mobilerun.cli.doctor import (
        Status,
        check_accessibility,
        check_adb,
        check_device,
        check_portal_state,
        fix_enable_accessibility,
    )

    adb_res = await check_adb(debug=False)
    if adb_res.status == Status.FAIL:
        return False, [f"ADB 检查失败: {adb_res.message}"]

    dev_res, device = await check_device(device_serial, debug=False)
    if device is None or dev_res.status == Status.FAIL:
        return False, [f"设备 {device_serial} 不可用: {dev_res.message}"]

    if wake_screen:
        try:
            await device.shell("input keyevent KEYCODE_WAKEUP")
            await device.shell("wm dismiss-keyguard")
        except Exception as exc:
            notes.append(f"唤醒屏幕告警: {exc}")

    if run_doctor:
        a11y_res, a11y_ok = await check_accessibility(device, debug=False)
        if not a11y_ok:
            fixed = await fix_enable_accessibility(device, debug=False)
            if not fixed:
                return False, [f"无障碍服务未就绪: {a11y_res.message}"]
            notes.append("无障碍服务已自动恢复")

        state_res, _ = await check_portal_state(device, use_tcp=True, debug=False)
        if state_res.status != Status.PASS:
            state_res, _ = await check_portal_state(device, use_tcp=False, debug=False)
        if state_res.status != Status.PASS:
            recover_script = Path("scripts/portal_recover.sh")
            if auto_recover_portal and recover_script.is_file():
                logger.warning(
                    "⚠️ Portal state check failed (%s); attempting portal_recover.sh",
                    state_res.message,
                )
                proc = await asyncio.create_subprocess_exec(
                    "bash",
                    str(recover_script),
                    device_serial,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                await proc.communicate()
                state_res, _ = await check_portal_state(device, use_tcp=True, debug=False)
                if state_res.status != Status.PASS:
                    state_res, _ = await check_portal_state(device, use_tcp=False, debug=False)
                if state_res.status == Status.PASS:
                    notes.append("Portal 经自动恢复后就绪")
            if state_res.status != Status.PASS:
                return False, [f"Portal 状态检查失败: {state_res.message}"]

    if warm_package:
        try:
            resumed = await device.shell(
                "dumpsys activity activities | grep -E 'mResumedActivity|topResumedActivity' | head -n 2"
            )
            if warm_package not in str(resumed or ""):
                await device.shell(f"monkey -p {warm_package} 1")
                await asyncio.sleep(3.0)
                notes.append(f"已预热拉起 {warm_package}")
            else:
                notes.append(f"{warm_package} 已在前台")
        except Exception as exc:
            notes.append(f"应用预热告警: {exc}")

    return True, notes


def _journal_events(run_dir: Optional[str]) -> list[dict[str, Any]]:
    if not run_dir:
        return []
    path = Path(run_dir) / "journal.jsonl"
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(evt, dict):
            events.append(evt)
    return events


def _has_high_risk_attempt(run_dir: Optional[str]) -> bool:
    for evt in _journal_events(run_dir):
        if evt.get("event") == "step" and evt.get("status") in {
            "STARTED",
            "VERIFIED",
            "UNKNOWN_OUTCOME",
        }:
            action = evt.get("action") or {}
            if action.get("risk") == "high":
                return True
    return False


def _place_tap_observation_blocked(run_dir: Optional[str]) -> bool:
    """True iff place blocked before any controls because a guarded tap never got a Portal snapshot."""
    for evt in _journal_events(run_dir):
        if evt.get("event") != "tap_readiness_blocked":
            continue
        reason = str(evt.get("reason") or "")
        if any(
            marker in reason
            for marker in ("Portal observation failed", "Portal returned a degraded observation")
        ):
            return True
    return False


def _cancel_tap_not_ready_only(run_dir: Optional[str]) -> bool:
    """True iff cancel failed solely because active cancel target was not found (zero tap sent)."""
    events = _journal_events(run_dir)
    saw_not_found = False
    for evt in events:
        if evt.get("event") == "cancel_target":
            if evt.get("found") is True:
                return False
            if evt.get("found") is False:
                saw_not_found = True
        if evt.get("event") == "step" and evt.get("status") == "VERIFIED":
            action = evt.get("action") or {}
            if action.get("risk") == "high":
                return False
    return saw_not_found


def _first_interruption_screenshot(run_dir: Optional[str]) -> Optional[Path]:
    if not run_dir:
        return None
    root = Path(run_dir)
    for evt in reversed(_journal_events(run_dir)):
        if evt.get("event") in {"interruption", "manual_review_required"} and evt.get(
            "screenshot_path"
        ):
            shot = root / str(evt["screenshot_path"])
            if shot.is_file():
                return shot
    return None


def _next_report_path(workflows_root: Path, day_iso: str) -> Path:
    reports_dir = workflows_root / BROKER_WORKFLOW_ID / "reports"
    output_dir = reports_dir / day_iso
    lookup_dirs = (output_dir, reports_dir)
    stem = day_iso
    number = 2
    while any(
        (directory / f"{stem}{ext}").exists()
        for directory in lookup_dirs
        for ext in (".html", ".json", ".png")
    ):
        stem = f"{day_iso}_{number:02d}"
        number += 1
    return output_dir / f"{stem}.html"


def _workflow_package(registry: WorkflowRegistry, workflow_id: str) -> Optional[str]:
    try:
        meta = registry.inspect(workflow_id)
        macro = json.loads(Path(meta["macro_path"]).read_text(encoding="utf-8"))
        for action in macro.get("actions") or []:
            if action.get("package"):
                return str(action["package"])
    except Exception:
        pass
    return None


def _preflight_throttle_seconds(preflight_cfg: dict[str, Any]) -> float:
    try:
        return max(
            0.0,
            float(preflight_cfg.get("alert_throttle_s", DEFAULT_PREFLIGHT_ALERT_THROTTLE_S)),
        )
    except (TypeError, ValueError):
        return DEFAULT_PREFLIGHT_ALERT_THROTTLE_S


def _format_preflight_recovery(
    schedule_name: str,
    stage_label: str,
    device: str,
    record: dict[str, Any],
) -> str:
    """Build the all-clear push sent once a failing preflight starts passing again."""
    failures = int(record.get("failures") or 0)
    suppressed = int(record.get("suppressed") or 0)
    first_ts = float(record.get("first_failed_at") or 0)
    recovered_ts = time.time()
    first_txt = (
        datetime.fromtimestamp(first_ts, INSPECTION_TZ).strftime("%H:%M:%S") if first_ts else "?"
    )
    recovered_txt = datetime.fromtimestamp(recovered_ts, INSPECTION_TZ).strftime("%H:%M:%S")
    duration_s = max(0.0, recovered_ts - first_ts) if first_ts else 0.0
    duration_txt = (
        f"{int(duration_s // 60)}分{int(duration_s % 60):02d}秒"
        if duration_s >= 60
        else f"{int(duration_s)}秒"
    )
    repeat_txt = f"已抑制 {suppressed} 条重复告警" if suppressed else "无重复告警"
    return (
        f"✅ 早盘巡检已恢复 [{schedule_name}] {stage_label}：设备 {device} 已恢复正常，巡检继续执行。\n"
        f"故障时段 {first_txt}–{recovered_txt}（约 {duration_txt}），"
        f"期间体检失败 {failures} 次，{repeat_txt}。\n"
        f"最近错误：{record.get('reason') or '未知'}"
    )


class ScheduleRunner:
    """Executes scheduled workflows and 3-stage morning broker inspections."""

    def __init__(
        self,
        workflows_root: str | Path = "workflows",
        *,
        config_path: str | Path = DEFAULT_SCHEDULES_PATH,
        preflight_fn: Optional[Callable[..., Any]] = None,
    ):
        self.workflows_root = Path(workflows_root)
        self.config_path = Path(config_path)
        self.registry = WorkflowRegistry(self.workflows_root)
        self.store = ScheduleStore(self.workflows_root)
        self._preflight_fn = preflight_fn or run_device_preflight

    def _get_schedule(self, config: dict[str, Any], schedule_id: str) -> dict[str, Any]:
        for sched in config.get("schedules") or []:
            if sched["id"] == schedule_id:
                return sched
        raise ValueError(f"Schedule not found: {schedule_id!r}")

    def _ensure_daily_batch(
        self,
        schedule: dict[str, Any],
        day_iso: str,
        broker_ids: list[str],
        profiles: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        existing = self.store.read_batch(schedule["id"], day_iso)
        if existing is not None:
            brokers_map = existing.setdefault("brokers", {})
            for bid in broker_ids:
                brokers_map.setdefault(
                    bid,
                    {
                        "broker_id": bid,
                        "broker_name": str((profiles.get(bid) or {}).get("broker_name") or bid),
                        "place": None,
                        "cancel": None,
                        "verify": None,
                    },
                )
            return existing
        return {
            "schedule_id": schedule["id"],
            "schedule_name": schedule["name"],
            "date": day_iso,
            "device": schedule.get("device") or "",
            "created_at": time.time(),
            "updated_at": time.time(),
            "brokers": {
                bid: {
                    "broker_id": bid,
                    "broker_name": str((profiles.get(bid) or {}).get("broker_name") or bid),
                    "place": None,
                    "cancel": None,
                    "verify": None,
                }
                for bid in broker_ids
            },
            "stages": {},
            "report": None,
            "events": [],
        }

    def _preview_dir(self, schedule_id: str, day_iso: str) -> Path:
        return self.store.batches_root / day_iso / f"{schedule_id}_notify"

    @staticmethod
    def _preflight_alert_key(day_iso: str, stage: str) -> str:
        return f"{day_iso}:{stage}"

    def _note_preflight_failure(
        self,
        schedule_id: str,
        alert_key: str,
        reason: str,
        *,
        throttle_s: float,
    ) -> dict[str, Any]:
        """Record a preflight failure and decide whether this one should alert.

        The daemon retries an unfinished slot every second, so an outage of a couple
        of minutes would otherwise push hundreds of identical alerts. Alert on the
        first failure, immediately on a reason change (offline -> unauthorized), and
        at most once per *throttle_s*; count the rest and fold them into the next
        alert / recovery notice.
        """
        decision: dict[str, Any] = {}
        now_ts = time.time()

        def _apply(entry: dict[str, Any]) -> None:
            alerts = entry.setdefault("preflight_alerts", {})
            rec = dict(alerts.get(alert_key) or {})
            failures = int(rec.get("failures") or 0) + 1
            suppressed = int(rec.get("suppressed") or 0)
            first_failed_at = float(rec.get("first_failed_at") or now_ts)
            last_alert_at = float(rec.get("last_alert_at") or 0)
            reason_changed = bool(rec) and rec.get("reason") != reason
            should_alert = (
                not rec or reason_changed or now_ts - last_alert_at >= max(0.0, throttle_s)
            )
            if should_alert:
                rec["last_alert_at"] = now_ts
            else:
                suppressed += 1
            rec.update(
                {
                    "first_failed_at": first_failed_at,
                    "reason": reason,
                    "failures": failures,
                    "suppressed": suppressed,
                }
            )
            alerts[alert_key] = rec
            if len(alerts) > 40:  # bound history across days
                for stale in sorted(alerts)[:-40]:
                    alerts.pop(stale, None)
            decision.update(
                {
                    "should_alert": should_alert,
                    "first_failed_at": first_failed_at,
                    "failures": failures,
                    "suppressed": suppressed,
                    "reason_changed": reason_changed,
                }
            )

        self.store.update_schedule_state(schedule_id, _apply)
        return decision

    def _consume_preflight_recovery(
        self, schedule_id: str, alert_key: str
    ) -> Optional[dict[str, Any]]:
        """Pop and return the failure record for *alert_key* after a healthy preflight."""
        info: dict[str, Any] = {}

        def _apply(entry: dict[str, Any]) -> None:
            rec = entry.setdefault("preflight_alerts", {}).pop(alert_key, None)
            if isinstance(rec, dict):
                info.update(rec)

        self.store.update_schedule_state(schedule_id, _apply)
        return info or None

    @staticmethod
    async def _announce_recovery(notifier: ExternalNotifier, message: str, preview_dir: Path) -> None:
        """Send the all-clear, but never let a slow push hold up an order or a cancel."""
        try:
            await asyncio.wait_for(
                notifier.send(message=message, alert=True, preview_dir=preview_dir),
                timeout=RECOVERY_NOTICE_MAX_S,
            )
        except asyncio.TimeoutError:
            logger.warning("⏳ Recovery notice still sending after %.0fs; starting the stage", RECOVERY_NOTICE_MAX_S)

    async def _run_single_workflow(
        self,
        workflow_id: str,
        *,
        device: str,
        params: dict[str, Any],
        on_divergence: str,
        allow_draft: bool,
        timeout_s: int,
        trigger: dict[str, Any],
        driver_box: Optional[dict[str, Any]] = None,
    ):
        return await asyncio.wait_for(
            self.registry.run(
                workflow_id,
                device_serial=device,
                params=params,
                on_divergence=on_divergence,
                allow_draft=allow_draft,
                trigger=trigger,
                driver_box=driver_box,
            ),
            timeout=timeout_s,
        )

    async def run_schedule(
        self,
        schedule_id: str,
        *,
        stage: str = "all",
        force: bool = False,
        dry_run: bool = False,
        enforce_cutoff: bool = True,
        allow_draft: bool = False,
        brokers_override: Optional[list[str]] = None,
        now_override: Optional[datetime] = None,
    ) -> dict[str, Any]:
        config = load_schedules_config(self.config_path)
        schedule = self._get_schedule(config, schedule_id)
        tz = get_timezone(config.get("timezone") or DEFAULT_TIMEZONE)
        now = now_override.astimezone(tz) if now_override else datetime.now(tz)
        day = now.date()
        day_iso = day.isoformat()

        if not schedule.get("enabled", True) and not force:
            return {"status": "SKIPPED_DISABLED", "schedule_id": schedule_id, "date": day_iso}

        cal_ok, cal_reason = is_calendar_match(day, schedule)
        if not cal_ok and not force:
            logger.info("⏭️ Schedule %s skipped by calendar (%s)", schedule_id, cal_reason)
            return {
                "status": "SKIPPED_CALENDAR",
                "schedule_id": schedule_id,
                "date": day_iso,
                "reason": cal_reason,
            }

        sched_state = self.store.get_schedule_state(schedule_id)
        if sched_state.get("paused_for_review") and not force and stage != "verify":
            reason = sched_state.get("pause_reason") or "上次存在 UNKNOWN_OUTCOME，等待人工核查"
            logger.error("🛑 Schedule %s blocked by circuit breaker: %s", schedule_id, reason)
            return {
                "status": "PAUSED_FOR_REVIEW",
                "schedule_id": schedule_id,
                "date": day_iso,
                "reason": reason,
            }

        device = str(schedule.get("device") or "").strip()
        if not device:
            return {
                "status": "FAILED",
                "schedule_id": schedule_id,
                "date": day_iso,
                "reason": "未在 schedules.yaml 中配置设备 serial",
            }

        notifier = ExternalNotifier(config.get("notifier") or {})
        effective_allow_draft = allow_draft and not (
            schedule.get("safety", {}).get("only_active_version", True) and not force
        )

        if schedule["kind"] == "workflow":
            return await self._run_generic_workflow_schedule(
                schedule=schedule,
                day_iso=day_iso,
                device=device,
                notifier=notifier,
                force=force,
                dry_run=dry_run,
                allow_draft=effective_allow_draft,
            )

        if stage not in {"login", "prewarm", "place", "cancel", "verify", "all"}:
            raise ValueError(f"Unsupported stage: {stage!r}")
        if stage == "login" and "login" not in schedule["stages"]:
            raise ValueError(f"Schedule {schedule_id} has no login stage configured")

        if stage == "all":
            results = {}
            for sub in ("login", "place", "cancel", "verify"):
                if sub not in schedule["stages"]:
                    continue
                results[sub] = await self.run_schedule(
                    schedule_id,
                    stage=sub,
                    force=force,
                    dry_run=dry_run,
                    enforce_cutoff=enforce_cutoff,
                    allow_draft=allow_draft,
                    brokers_override=brokers_override,
                    now_override=now_override,
                )
            return {
                "status": "COMPLETED",
                "schedule_id": schedule_id,
                "date": day_iso,
                "stages": results,
            }

        return await self._run_broker_stage(
            config=config,
            schedule=schedule,
            stage=stage,
            now=now,
            day_iso=day_iso,
            device=device,
            notifier=notifier,
            force=force,
            dry_run=dry_run,
            enforce_cutoff=enforce_cutoff,
            allow_draft=effective_allow_draft,
            brokers_override=brokers_override,
        )

    async def _run_generic_workflow_schedule(
        self,
        *,
        schedule: dict[str, Any],
        day_iso: str,
        device: str,
        notifier: ExternalNotifier,
        force: bool,
        dry_run: bool,
        allow_draft: bool,
    ) -> dict[str, Any]:
        sid = schedule["id"]
        slot_key = f"{day_iso}:workflow"
        sched_state = self.store.get_schedule_state(sid)
        if not force and slot_key in (sched_state.get("completed_slots") or {}):
            return {"status": "SKIPPED_ALREADY_RAN", "schedule_id": sid, "date": day_iso}
        jobs = schedule.get("jobs") or []
        if dry_run:
            return {
                "status": "DRY_RUN",
                "schedule_id": sid,
                "date": day_iso,
                "device": device,
                "jobs": jobs,
            }

        preflight_cfg = schedule.get("preflight") or {}
        ok, pf_notes = await self._preflight_fn(
            device,
            run_doctor=bool(preflight_cfg.get("doctor", True)),
            auto_recover_portal=bool(preflight_cfg.get("auto_recover_portal", True)),
            wake_screen=bool(preflight_cfg.get("wake_screen", True)),
        )
        alert_key = self._preflight_alert_key(day_iso, "workflow")
        if not ok:
            reason = "; ".join(pf_notes)
            logger.error("🛑 Schedule %s preflight failed: %s", sid, reason)
            notice = self._note_preflight_failure(
                sid,
                alert_key,
                reason,
                throttle_s=_preflight_throttle_seconds(preflight_cfg),
            )
            if notice["should_alert"]:
                suffix = (
                    f"\n（此前已抑制 {notice['suppressed']} 条重复告警）"
                    if notice["suppressed"]
                    else ""
                )
                await notifier.send(
                    message=f"🛑 定时任务 [{schedule['name']}] 前置体检失败：{reason}{suffix}",
                    alert=True,
                    preview_dir=self._preview_dir(sid, day_iso),
                )
            else:
                logger.warning(
                    "⏳ Schedule %s preflight still failing (alert suppressed, %d repeated): %s",
                    sid,
                    notice["suppressed"],
                    reason,
                )
            return {"status": "PREFLIGHT_FAILED", "schedule_id": sid, "reason": reason}

        recovery = self._consume_preflight_recovery(sid, alert_key)
        if recovery:
            logger.info("✅ Schedule %s preflight recovered; sending recovery notice", sid)
            await self._announce_recovery(
                notifier,
                _format_preflight_recovery(schedule["name"], "前置体检", device, recovery),
                self._preview_dir(sid, day_iso),
            )

        job_results = []
        any_failed = False
        unknown_found = False
        for job in jobs:
            wf_id = job["workflow_id"]
            try:
                res = await self._run_single_workflow(
                    wf_id,
                    device=device,
                    params=job.get("params") or {},
                    on_divergence=job.get("on_divergence", "stop"),
                    allow_draft=allow_draft,
                    timeout_s=int(job.get("timeout_s", 300)),
                    trigger={"type": "schedule", "schedule_id": sid, "date": day_iso},
                )
                entry = {
                    "workflow_id": wf_id,
                    "status": res.status,
                    "success": res.success,
                    "run_id": res.details.get("run_id"),
                    "run_dir": res.details.get("run_dir"),
                    "failure_reason": res.failure_reason,
                }
            except asyncio.TimeoutError:
                entry = {
                    "workflow_id": wf_id,
                    "status": "TIMEOUT",
                    "success": False,
                    "failure_reason": f"执行超时 ({job.get('timeout_s', 300)}s)",
                }
            except Exception as exc:
                entry = {
                    "workflow_id": wf_id,
                    "status": "ERROR",
                    "success": False,
                    "failure_reason": f"{type(exc).__name__}: {exc}",
                }
            job_results.append(entry)
            if not entry["success"]:
                any_failed = True
            if entry["status"] == "UNKNOWN_OUTCOME":
                unknown_found = True

        if unknown_found and schedule.get("safety", {}).get("pause_on_unknown_outcome", True):
            self.store.pause_schedule(sid, "定时任务出现 UNKNOWN_OUTCOME，需人工核查后解除熔断")

        final_status = "UNKNOWN_OUTCOME" if unknown_found else ("FAILED" if any_failed else "SUCCESS")
        self.store.update_schedule_state(
            sid,
            lambda e: (
                e.setdefault("completed_slots", {}).__setitem__(
                    slot_key, {"status": final_status, "finished_at": time.time()}
                ),
                e.__setitem__("last_run", {"date": day_iso, "status": final_status, "ts": time.time()}),
            ),
        )
        summary = f"{'🏁' if final_status == 'SUCCESS' else '🛑'} 定时任务 [{schedule['name']}] {final_status}"
        await notifier.send(
            message=summary,
            alert=(final_status != "SUCCESS"),
            preview_dir=self._preview_dir(sid, day_iso),
        )
        return {
            "status": final_status,
            "schedule_id": sid,
            "date": day_iso,
            "jobs": job_results,
        }

    async def _run_broker_stage(
        self,
        *,
        config: dict[str, Any],
        schedule: dict[str, Any],
        stage: str,
        now: datetime,
        day_iso: str,
        device: str,
        notifier: ExternalNotifier,
        force: bool,
        dry_run: bool,
        enforce_cutoff: bool,
        allow_draft: bool,
        brokers_override: Optional[list[str]],
    ) -> dict[str, Any]:
        sid = schedule["id"]
        slot_key = f"{day_iso}:{stage}"
        sched_state = self.store.get_schedule_state(sid)
        if not force and slot_key in (sched_state.get("completed_slots") or {}):
            logger.info("⏭️ Schedule %s stage %s already ran on %s", sid, stage, day_iso)
            return {"status": "SKIPPED_ALREADY_RAN", "schedule_id": sid, "stage": stage, "date": day_iso}

        profiles = load_broker_profiles(config.get("profile_path") or DEFAULT_PROFILES_PATH)
        broker_ids = list(brokers_override) if brokers_override else list(schedule.get("brokers") or [])
        stages_cfg = schedule["stages"]
        preflight_cfg = schedule.get("preflight") or {}

        if stage == "prewarm":
            cancel_wf = stages_cfg["cancel"]["workflow_id"]
            pkg = _workflow_package(self.registry, cancel_wf)
            if dry_run:
                return {"status": "DRY_RUN", "stage": "prewarm", "device": device, "package": pkg}
            ok, pf_notes = await self._preflight_fn(
                device,
                run_doctor=bool(preflight_cfg.get("doctor", True)),
                auto_recover_portal=bool(preflight_cfg.get("auto_recover_portal", True)),
                wake_screen=bool(preflight_cfg.get("wake_screen", True)),
                warm_package=pkg,
            )
            status = "SUCCESS" if ok else "PREFLIGHT_FAILED"
            self.store.update_schedule_state(
                sid,
                lambda e: e.setdefault("completed_slots", {}).__setitem__(
                    slot_key, {"status": status, "finished_at": time.time()}
                ),
            )
            if not ok:
                await notifier.send(
                    message=f"🛑 早盘撤单前预热体检失败 [{schedule['name']}]：{'; '.join(pf_notes)}",
                    alert=True,
                    preview_dir=self._preview_dir(sid, day_iso),
                )
            return {"status": status, "stage": "prewarm", "notes": pf_notes}

        stage_cfg = stages_cfg[stage]
        wf_id = stage_cfg["workflow_id"]
        cutoff_str = stage_cfg.get("cutoff")
        tz = now.tzinfo
        cutoff_dt = (
            datetime.combine(now.date(), parse_hms(cutoff_str), tzinfo=tz)
            if cutoff_str and enforce_cutoff
            else None
        )

        if dry_run:
            missing_profiles = [bid for bid in broker_ids if bid not in profiles]
            wf_ok = True
            wf_err = None
            try:
                meta = self.registry.inspect(wf_id)
                if not allow_draft and meta.get("status") != "active":
                    wf_ok = False
                    wf_err = f"{wf_id} 尚未发布 active 版本"
            except Exception as exc:
                wf_ok = False
                wf_err = str(exc)
            return {
                "status": "DRY_RUN",
                "schedule_id": sid,
                "stage": stage,
                "date": day_iso,
                "device": device,
                "workflow_id": wf_id,
                "workflow_ready": wf_ok,
                "workflow_error": wf_err,
                "brokers": broker_ids,
                "missing_profiles": missing_profiles,
                "cutoff": cutoff_str,
            }

        batch = self._ensure_daily_batch(schedule, day_iso, broker_ids, profiles)
        if cutoff_dt is not None and datetime.now(tz) >= cutoff_dt:
            reason = f"当前已超过 {stage} 硬截止时间 {cutoff_str}"
            logger.error("🛑 %s (%s)", reason, sid)
            await notifier.send(
                message=f"🛑 早盘巡检 [{schedule['name']}] 阶段 {stage} 错过时间窗口：{reason}",
                alert=True,
                preview_dir=self._preview_dir(sid, day_iso),
            )
            return {"status": "WINDOW_MISSED", "stage": stage, "reason": reason}

        # Preflight once per stage (for cancel, skip heavy doctor if prewarm just succeeded < 3 min ago).
        recent_prewarm = (sched_state.get("completed_slots") or {}).get(f"{day_iso}:prewarm")
        prewarm_fresh = (
            stage == "cancel"
            and isinstance(recent_prewarm, dict)
            and recent_prewarm.get("status") == "SUCCESS"
            and (time.time() - float(recent_prewarm.get("finished_at") or 0)) < 240
        )
        warm_pkg = _workflow_package(self.registry, wf_id) if stage in {"login", "place", "cancel", "verify"} else None
        ok, pf_notes = await self._preflight_fn(
            device,
            run_doctor=bool(preflight_cfg.get("doctor", True)) and not prewarm_fresh,
            auto_recover_portal=bool(preflight_cfg.get("auto_recover_portal", True)),
            wake_screen=bool(preflight_cfg.get("wake_screen", True)),
            warm_package=warm_pkg,
        )
        alert_key = self._preflight_alert_key(day_iso, stage)
        if not ok:
            reason = "; ".join(pf_notes)
            batch["stages"][stage] = {
                "status": "PREFLIGHT_FAILED",
                "reason": reason,
                "finished_at": time.time(),
            }
            self.store.write_batch(sid, day_iso, batch)
            notice = self._note_preflight_failure(
                sid,
                alert_key,
                reason,
                throttle_s=_preflight_throttle_seconds(preflight_cfg),
            )
            if notice["should_alert"]:
                suffix = (
                    f"\n（此前已抑制 {notice['suppressed']} 条重复告警）"
                    if notice["suppressed"]
                    else ""
                )
                await notifier.send(
                    message=f"🛑 早盘巡检 [{schedule['name']}] 阶段 {stage} 体检失败：{reason}{suffix}",
                    alert=True,
                    preview_dir=self._preview_dir(sid, day_iso),
                )
            else:
                logger.warning(
                    "⏳ %s [%s] preflight still failing (alert suppressed, %d repeated): %s",
                    sid,
                    stage,
                    notice["suppressed"],
                    reason,
                )
            return {"status": "PREFLIGHT_FAILED", "stage": stage, "reason": reason}

        recovery = self._consume_preflight_recovery(sid, alert_key)
        if recovery:
            logger.info("✅ %s [%s] preflight recovered; sending recovery notice", sid, stage)
            await self._announce_recovery(
                notifier,
                _format_preflight_recovery(schedule["name"], f"阶段 {stage}", device, recovery),
                self._preview_dir(sid, day_iso),
            )

        if stage == "login":
            return await self._exec_login_stage(
                schedule=schedule,
                stage_cfg=stage_cfg,
                batch=batch,
                broker_ids=broker_ids,
                profiles=profiles,
                day_iso=day_iso,
                device=device,
                cutoff_dt=cutoff_dt,
                allow_draft=allow_draft,
                notifier=notifier,
            )
        if stage == "place":
            return await self._exec_place_stage(
                schedule=schedule,
                stage_cfg=stage_cfg,
                batch=batch,
                broker_ids=broker_ids,
                profiles=profiles,
                day_iso=day_iso,
                device=device,
                cutoff_dt=cutoff_dt,
                allow_draft=allow_draft,
                notifier=notifier,
            )
        if stage == "cancel":
            return await self._exec_cancel_stage(
                schedule=schedule,
                stage_cfg=stage_cfg,
                batch=batch,
                broker_ids=broker_ids,
                profiles=profiles,
                day_iso=day_iso,
                device=device,
                cutoff_dt=cutoff_dt,
                allow_draft=allow_draft,
                notifier=notifier,
                explicit_brokers=bool(brokers_override),
            )
        return await self._exec_verify_stage(
            schedule=schedule,
            stage_cfg=stage_cfg,
            batch=batch,
            broker_ids=broker_ids,
            profiles=profiles,
            day_iso=day_iso,
            device=device,
            allow_draft=allow_draft,
            notifier=notifier,
        )

    async def _exec_login_stage(
        self,
        *,
        schedule: dict[str, Any],
        stage_cfg: dict[str, Any],
        batch: dict[str, Any],
        broker_ids: list[str],
        profiles: dict[str, dict[str, Any]],
        day_iso: str,
        device: str,
        cutoff_dt: Optional[datetime],
        allow_draft: bool,
        notifier: ExternalNotifier,
    ) -> dict[str, Any]:
        # Session-only, no trade side effect: a failed login is alerted and the
        # later stages still fall back to password login for that broker.
        sid = schedule["id"]
        timeout_s = int(stage_cfg.get("per_broker_timeout_s", 60))
        started_at = time.time()
        alerts: list[str] = []
        driver_box: dict[str, Any] = {}
        for bid in broker_ids:
            bname = batch["brokers"][bid]["broker_name"]
            profile = profiles.get(bid)
            if cutoff_dt is not None and datetime.now(cutoff_dt.tzinfo) >= cutoff_dt:
                rec = {"status": "WINDOW_MISSED", "success": False,
                       "failure_reason": f"达到预登录截止时间 {stage_cfg.get('cutoff')}，未登录"}
            elif not profile:
                rec = {"status": "FAILED", "success": False, "failure_reason": f"broker profile not found: {bid}"}
            else:
                logger.info("🔑 [Stage 0 预登录] 开始 %s (%s)", bname, bid)
                try:
                    res = await self._run_single_workflow(
                        stage_cfg["workflow_id"],
                        device=device,
                        params={**profile, "broker_id": bid},
                        on_divergence=stage_cfg.get("on_divergence", "stop"),
                        allow_draft=allow_draft,
                        timeout_s=timeout_s,
                        trigger={"type": "schedule", "schedule_id": sid, "stage": "login", "date": day_iso},
                        driver_box=driver_box,
                    )
                    rec = {
                        "status": res.status,
                        "success": res.success,
                        "run_id": res.details.get("run_id"),
                        "run_dir": res.details.get("run_dir"),
                        "failure_reason": res.failure_reason,
                    }
                except asyncio.TimeoutError:
                    rec = {"status": "TIMEOUT", "success": False, "failure_reason": f"预登录超时 ({timeout_s}s)"}
                except Exception as exc:
                    rec = {"status": "FAILED", "success": False, "failure_reason": f"{type(exc).__name__}: {exc}"}
            rec["finished_at"] = time.time()
            batch["brokers"][bid]["login"] = rec
            self.store.write_batch(sid, day_iso, batch)
            if not rec["success"]:
                alerts.append(f"{bname}: {rec['status']} ({rec.get('failure_reason') or '无详情'})")

        stage_status = "SUCCESS" if not alerts else "PARTIAL_OR_FAILED"
        elapsed = round(time.time() - started_at, 1)
        batch["stages"]["login"] = {
            "status": stage_status,
            "started_at": started_at,
            "finished_at": time.time(),
            "elapsed_s": elapsed,
            "alerts": alerts,
        }
        self.store.write_batch(sid, day_iso, batch)
        self.store.update_schedule_state(
            sid,
            lambda e: e.setdefault("completed_slots", {}).__setitem__(
                f"{day_iso}:login", {"status": stage_status, "finished_at": time.time()}
            ),
        )
        if alerts:
            await notifier.send(
                message="⚠️ 早盘 Stage 0（预登录）部分券商未登录，后续阶段将回退为输密码登录：\n"
                + "\n".join(f"- {a}" for a in alerts),
                alert=True,
                preview_dir=self._preview_dir(sid, day_iso),
            )
        return {"status": stage_status, "stage": "login", "date": day_iso, "elapsed_s": elapsed, "alerts": alerts}

    async def _exec_place_stage(
        self,
        *,
        schedule: dict[str, Any],
        stage_cfg: dict[str, Any],
        batch: dict[str, Any],
        broker_ids: list[str],
        profiles: dict[str, dict[str, Any]],
        day_iso: str,
        device: str,
        cutoff_dt: Optional[datetime],
        allow_draft: bool,
        notifier: ExternalNotifier,
    ) -> dict[str, Any]:
        sid = schedule["id"]
        wf_id = stage_cfg["workflow_id"]
        timeout_s = int(stage_cfg.get("per_broker_timeout_s", 150))
        on_div = stage_cfg.get("on_divergence", "recover")
        defer_blocked_once = bool(stage_cfg.get("defer_blocked_once", True))
        started_at = time.time()
        alerts: list[str] = []
        driver_box: dict[str, Any] = {}

        queue: list[str] = list(broker_ids)
        deferred_once: set[str] = set()
        while queue:
            bid = queue.pop(0)
            if cutoff_dt is not None and datetime.now(cutoff_dt.tzinfo) >= cutoff_dt:
                remaining = [bid, *queue]
                for rem_id in remaining:
                    rem_name = batch["brokers"][rem_id]["broker_name"]
                    if rem_id in deferred_once:
                        # Retry never got a slot: keep the earlier BLOCKED record, but alert.
                        alerts.append(f"{rem_name}: 达到截止时间，未完成下单重试")
                        continue
                    batch["brokers"][rem_id]["place"] = {
                        "status": "WINDOW_MISSED",
                        "placed": False,
                        "failure_reason": f"达到盘前下单截止时间 {stage_cfg.get('cutoff')}",
                        "finished_at": time.time(),
                    }
                    alerts.append(f"{rem_name}: 达到截止时间跳过下单")
                self.store.write_batch(sid, day_iso, batch)
                logger.error(
                    "🛑 [Stage 1 下单] 达到截止时间 %s，剩余 %d 家未下单：%s",
                    stage_cfg.get("cutoff"),
                    len(remaining),
                    ", ".join(remaining),
                )
                break

            bname = batch["brokers"][bid]["broker_name"]
            profile = profiles.get(bid)
            if not profile:
                batch["brokers"][bid]["place"] = {
                    "status": "FAILED",
                    "placed": False,
                    "failure_reason": f"broker profile not found: {bid}",
                    "finished_at": time.time(),
                }
                alerts.append(f"{bid}: 缺少券商配置")
                self.store.write_batch(sid, day_iso, batch)
                continue

            params = {**profile, "broker_id": bid}
            logger.info("📌 [Stage 1 下单] 开始 %s (%s)", bname, bid)
            try:
                res = await self._run_single_workflow(
                    wf_id,
                    device=device,
                    params=params,
                    on_divergence=on_div,
                    allow_draft=allow_draft,
                    timeout_s=timeout_s,
                    trigger={"type": "schedule", "schedule_id": sid, "stage": "place", "date": day_iso},
                    driver_box=driver_box,
                )
                run_dir = res.details.get("run_dir")
                placed = bool(
                    res.success
                    or res.status == "UNKNOWN_OUTCOME"
                    or _has_high_risk_attempt(run_dir)
                )
                if (
                    not res.success
                    and defer_blocked_once
                    and bid not in deferred_once
                    and not placed
                    and _place_tap_observation_blocked(run_dir)
                    and (
                        cutoff_dt is None
                        or (cutoff_dt - datetime.now(cutoff_dt.tzinfo)).total_seconds() > 20
                    )
                ):
                    deferred_once.add(bid)
                    queue.append(bid)
                    batch["brokers"][bid]["place"] = {
                        "status": "DEFERRED_ONCE",
                        "success": False,
                        "placed": False,
                        "deferred": True,
                        "run_id": res.details.get("run_id"),
                        "run_dir": run_dir,
                        "failure_reason": "等待交易入口 Portal 快照超时（未点击任何控件），已移至队尾稍后重试一次",
                        "finished_at": time.time(),
                    }
                    self.store.write_batch(sid, day_iso, batch)
                    logger.warning(
                        "⏳ [Stage 1 下单] %s 交易入口快照超时（未点击），移至队尾稍后重试一次", bname
                    )
                    continue

                rec = {
                    "status": res.status,
                    "success": res.success,
                    "placed": placed,
                    "deferred": bid in deferred_once,
                    "run_id": res.details.get("run_id"),
                    "run_dir": run_dir,
                    "failure_reason": res.failure_reason,
                    "finished_at": time.time(),
                }
            except asyncio.TimeoutError:
                rec = {
                    "status": "UNKNOWN_OUTCOME",
                    "success": False,
                    "placed": True,  # Conservative: might have tapped buy before timeout.
                    "deferred": bid in deferred_once,
                    "failure_reason": f"下单阶段超时 ({timeout_s}s)",
                    "finished_at": time.time(),
                }
            except Exception as exc:
                rec = {
                    "status": "FAILED",
                    "success": False,
                    "placed": False,
                    "deferred": bid in deferred_once,
                    "failure_reason": f"{type(exc).__name__}: {exc}",
                    "finished_at": time.time(),
                }
            batch["brokers"][bid]["place"] = rec
            self.store.write_batch(sid, day_iso, batch)
            if not rec.get("success"):
                alerts.append(
                    f"{bname}: {rec['status']} ({rec.get('failure_reason') or '无详情'})"
                )

        stage_status = "SUCCESS" if not alerts else "PARTIAL_OR_FAILED"
        batch["stages"]["place"] = {
            "status": stage_status,
            "started_at": started_at,
            "finished_at": time.time(),
            "alerts": alerts,
        }
        self.store.write_batch(sid, day_iso, batch)
        self.store.update_schedule_state(
            sid,
            lambda e: (
                e.setdefault("completed_slots", {}).__setitem__(
                    f"{day_iso}:place", {"status": stage_status, "finished_at": time.time()}
                ),
                e.__setitem__(
                    "last_run",
                    {"date": day_iso, "stage": "place", "status": stage_status, "ts": time.time()},
                ),
            ),
        )
        if alerts:
            await notifier.send(
                message="⚠️ 早盘 Stage 1（盘前下单）部分异常：\n" + "\n".join(f"- {a}" for a in alerts),
                alert=True,
                preview_dir=self._preview_dir(sid, day_iso),
            )
        return {"status": stage_status, "stage": "place", "date": day_iso, "alerts": alerts}

    async def _exec_cancel_stage(
        self,
        *,
        schedule: dict[str, Any],
        stage_cfg: dict[str, Any],
        batch: dict[str, Any],
        broker_ids: list[str],
        profiles: dict[str, dict[str, Any]],
        day_iso: str,
        device: str,
        cutoff_dt: Optional[datetime],
        allow_draft: bool,
        notifier: ExternalNotifier,
        explicit_brokers: bool,
    ) -> dict[str, Any]:
        sid = schedule["id"]
        wf_id = stage_cfg["workflow_id"]
        timeout_s = int(stage_cfg.get("per_broker_timeout_s", 40))
        on_div = stage_cfg.get("on_divergence", "stop")
        defer_unready_once = bool(stage_cfg.get("defer_unready_once", True))
        started_at = time.time()

        # Only cancel brokers that placed an order (or had unknown buy outcome) in Stage 1,
        # unless the operator explicitly passed --brokers for standalone Stage 2 testing.
        queue: list[str] = []
        skipped: list[str] = []
        for bid in broker_ids:
            place_rec = (batch["brokers"].get(bid) or {}).get("place")
            if explicit_brokers or place_rec is None or place_rec.get("placed"):
                queue.append(bid)
            else:
                batch["brokers"][bid]["cancel"] = {
                    "status": "SKIPPED_NOT_PLACED",
                    "success": True,
                    "finished_at": time.time(),
                }
                skipped.append(bid)
        self.store.write_batch(sid, day_iso, batch)

        deferred_once: set[str] = set()
        urgent_alerts: list[str] = []
        paused_brokers: list[str] = []
        first_shot: Optional[Path] = None
        driver_box: dict[str, Any] = {}

        while queue:
            bid = queue.pop(0)
            bname = batch["brokers"][bid]["broker_name"]
            if cutoff_dt is not None and datetime.now(cutoff_dt.tzinfo) >= cutoff_dt:
                remaining = [bid, *queue]
                for rem_id in remaining:
                    rem_name = batch["brokers"][rem_id]["broker_name"]
                    batch["brokers"][rem_id]["cancel"] = {
                        "status": "WINDOW_MISSED",
                        "success": False,
                        "failure_reason": f"达到 09:20 前撤单硬截止时间 {stage_cfg.get('cutoff')}，未执行撤单",
                        "finished_at": time.time(),
                    }
                    urgent_alerts.append(f"{rem_name}: 错过撤单窗口 ({stage_cfg.get('cutoff')})")
                    paused_brokers.append(rem_id)
                self.store.write_batch(sid, day_iso, batch)
                logger.error(
                    "🛑 [Stage 2 撤单] 达到硬截止时间 %s，剩余 %d 家未撤单：%s",
                    stage_cfg.get("cutoff"),
                    len(remaining),
                    ", ".join(remaining),
                )
                break

            profile = profiles.get(bid)
            if not profile:
                batch["brokers"][bid]["cancel"] = {
                    "status": "FAILED",
                    "success": False,
                    "failure_reason": f"broker profile not found: {bid}",
                    "finished_at": time.time(),
                }
                urgent_alerts.append(f"{bid}: 缺少券商配置")
                self.store.write_batch(sid, day_iso, batch)
                continue

            params = {**profile, "broker_id": bid}
            logger.info("⚡ [Stage 2 撤单] 开始 %s (%s)", bname, bid)
            try:
                res = await self._run_single_workflow(
                    wf_id,
                    device=device,
                    params=params,
                    on_divergence=on_div,
                    allow_draft=allow_draft,
                    timeout_s=timeout_s,
                    trigger={"type": "schedule", "schedule_id": sid, "stage": "cancel", "date": day_iso},
                    driver_box=driver_box,
                )
                run_dir = res.details.get("run_dir")
                if (
                    not res.success
                    and defer_unready_once
                    and bid not in deferred_once
                    and _cancel_tap_not_ready_only(run_dir)
                    and (
                        cutoff_dt is None
                        or (cutoff_dt - datetime.now(cutoff_dt.tzinfo)).total_seconds() > 20
                    )
                ):
                    deferred_once.add(bid)
                    queue.append(bid)
                    batch["brokers"][bid]["cancel"] = {
                        "status": "DEFERRED_ONCE",
                        "success": False,
                        "deferred": True,
                        "run_id": res.details.get("run_id"),
                        "run_dir": run_dir,
                        "failure_reason": "暂未出现可撤按钮（未触发点击），已移至队尾稍后重试一次",
                        "finished_at": time.time(),
                    }
                    self.store.write_batch(sid, day_iso, batch)
                    logger.warning(
                        "⏳ [Stage 2 撤单] %s 暂未可撤（未点击），移至队尾稍后重试一次", bname
                    )
                    continue

                rec = {
                    "status": res.status,
                    "success": res.success,
                    "deferred": bid in deferred_once,
                    "run_id": res.details.get("run_id"),
                    "run_dir": run_dir,
                    "failure_reason": res.failure_reason,
                    "finished_at": time.time(),
                }
                if not res.success:
                    if first_shot is None:
                        first_shot = _first_interruption_screenshot(run_dir)
                    urgent_alerts.append(
                        f"{bname}: {res.status} ({res.failure_reason or '撤单失败'})"
                    )
                    if res.status == "UNKNOWN_OUTCOME" or _has_high_risk_attempt(run_dir):
                        paused_brokers.append(bid)
            except asyncio.TimeoutError:
                rec = {
                    "status": "UNKNOWN_OUTCOME",
                    "success": False,
                    "deferred": bid in deferred_once,
                    "failure_reason": f"撤单超时 ({timeout_s}s)",
                    "finished_at": time.time(),
                }
                urgent_alerts.append(f"{bname}: 撤单超时 ({timeout_s}s)")
                paused_brokers.append(bid)
            except Exception as exc:
                rec = {
                    "status": "FAILED",
                    "success": False,
                    "deferred": bid in deferred_once,
                    "failure_reason": f"{type(exc).__name__}: {exc}",
                    "finished_at": time.time(),
                }
                urgent_alerts.append(f"{bname}: 异常中断 ({exc})")

            batch["brokers"][bid]["cancel"] = rec
            self.store.write_batch(sid, day_iso, batch)

        stage_status = "SUCCESS" if not urgent_alerts else "ALERT"
        batch["stages"]["cancel"] = {
            "status": stage_status,
            "started_at": started_at,
            "finished_at": time.time(),
            "elapsed_s": round(time.time() - started_at, 1),
            "skipped": skipped,
            "alerts": urgent_alerts,
        }
        self.store.write_batch(sid, day_iso, batch)
        self.store.update_schedule_state(
            sid,
            lambda e: (
                e.setdefault("completed_slots", {}).__setitem__(
                    f"{day_iso}:cancel", {"status": stage_status, "finished_at": time.time()}
                ),
                e.__setitem__(
                    "last_run",
                    {"date": day_iso, "stage": "cancel", "status": stage_status, "ts": time.time()},
                ),
            ),
        )
        if urgent_alerts:
            msg = (
                f"🛑 紧急：早盘 Stage 2（极速撤单）出现异常/未撤单（耗时 {round(time.time() - started_at, 1)}s）：\n"
                + "\n".join(f"- {a}" for a in urgent_alerts)
                + "\n请立即人工核对账户委托！"
            )
            await notifier.send(
                message=msg,
                image_path=first_shot,
                alert=True,
                preview_dir=self._preview_dir(sid, day_iso),
            )
        if paused_brokers and schedule.get("safety", {}).get("pause_on_unknown_outcome", True):
            self.store.pause_schedule(
                sid,
                f"Stage 2 撤单存在未确认/错过窗口券商：{', '.join(dict.fromkeys(paused_brokers))}",
                brokers=paused_brokers,
            )
        return {
            "status": stage_status,
            "stage": "cancel",
            "date": day_iso,
            "elapsed_s": round(time.time() - started_at, 1),
            "alerts": urgent_alerts,
        }

    async def _exec_verify_stage(
        self,
        *,
        schedule: dict[str, Any],
        stage_cfg: dict[str, Any],
        batch: dict[str, Any],
        broker_ids: list[str],
        profiles: dict[str, dict[str, Any]],
        day_iso: str,
        device: str,
        allow_draft: bool,
        notifier: ExternalNotifier,
    ) -> dict[str, Any]:
        sid = schedule["id"]
        wf_id = stage_cfg["workflow_id"]
        timeout_s = int(stage_cfg.get("per_broker_timeout_s", 120))
        on_div = stage_cfg.get("on_divergence", "recover")
        started_at = time.time()
        driver_box: dict[str, Any] = {}

        for bid in broker_ids:
            bentry = batch["brokers"][bid]
            place_rec = bentry.get("place")
            # Skip Stage 3 read-only verify only if Stage 1 failed before placing any order AND Stage 2 didn't run.
            if place_rec is not None and not place_rec.get("placed") and (
                not bentry.get("cancel") or bentry["cancel"].get("status") == "SKIPPED_NOT_PLACED"
            ):
                bentry["verify"] = {"status": "SKIPPED_NOT_PLACED", "success": False, "finished_at": time.time()}
                self.store.write_batch(sid, day_iso, batch)
                continue

            profile = profiles.get(bid)
            if not profile:
                continue
            params = {**profile, "broker_id": bid}
            logger.info("🔍 [Stage 3 核验] 开始 %s (%s)", bentry["broker_name"], bid)
            try:
                res = await self._run_single_workflow(
                    wf_id,
                    device=device,
                    params=params,
                    on_divergence=on_div,
                    allow_draft=allow_draft,
                    timeout_s=timeout_s,
                    trigger={"type": "schedule", "schedule_id": sid, "stage": "verify", "date": day_iso},
                    driver_box=driver_box,
                )
                bentry["verify"] = {
                    "status": res.status,
                    "success": res.success,
                    "run_id": res.details.get("run_id"),
                    "run_dir": res.details.get("run_dir"),
                    "failure_reason": res.failure_reason,
                    "finished_at": time.time(),
                }
            except asyncio.TimeoutError:
                bentry["verify"] = {
                    "status": "TIMEOUT",
                    "success": False,
                    "failure_reason": f"核验超时 ({timeout_s}s)",
                    "finished_at": time.time(),
                }
            except Exception as exc:
                bentry["verify"] = {
                    "status": "FAILED",
                    "success": False,
                    "failure_reason": f"{type(exc).__name__}: {exc}",
                    "finished_at": time.time(),
                }
            self.store.write_batch(sid, day_iso, batch)

        # Build merged multi-stage audit report (HTML / JSON / PNG).
        rows: list[dict[str, Any]] = []
        unresolved_unknown: list[str] = []
        for bid in broker_ids:
            bentry = batch["brokers"][bid]
            run_dirs = [
                rec["run_dir"]
                for key in ("place", "cancel", "verify")
                for rec in [bentry.get(key)]
                if isinstance(rec, dict) and rec.get("run_dir")
            ]
            extra_notes = []
            for key, label in (("place", "盘前下单"), ("cancel", "早盘撤单"), ("verify", "撤单核验")):
                rec = bentry.get(key)
                if isinstance(rec, dict) and rec.get("status") in {"WINDOW_MISSED", "TIMEOUT"}:
                    extra_notes.append(f"{label}：{rec.get('failure_reason') or rec['status']}")
            row = build_merged_audit_row(
                run_dirs,
                broker_name=bentry["broker_name"],
                extra_notes=extra_notes,
            )
            if row["conclusion"] == "未知":
                unresolved_unknown.append(bid)
            rows.append(row)

        report_html = _next_report_path(self.workflows_root, day_iso)
        generate_audit_report(rows, report_html)
        report_png = report_html.with_suffix(".png")
        report_info = {
            "html": str(report_html),
            "json": str(report_html.with_suffix(".json")),
            "png": str(report_png) if report_png.exists() else None,
        }
        batch["report"] = report_info

        passed = sum(1 for r in rows if r["conclusion"] == "PASS")
        warnings = sum(1 for r in rows if r["conclusion"] == "警告")
        failed = sum(1 for r in rows if r["conclusion"] == "失败")
        unknown = sum(1 for r in rows if r["conclusion"] == "未知")
        stage_status = "SUCCESS" if failed == 0 and unknown == 0 else "ALERT"
        batch["stages"]["verify"] = {
            "status": stage_status,
            "started_at": started_at,
            "finished_at": time.time(),
            "summary": {"passed": passed, "warnings": warnings, "failed": failed, "unknown": unknown},
        }
        self.store.write_batch(sid, day_iso, batch)

        if unresolved_unknown and schedule.get("safety", {}).get("pause_on_unknown_outcome", True):
            self.store.pause_schedule(
                sid,
                f"早盘巡检存在未确认结果券商：{', '.join(unresolved_unknown)}",
                brokers=unresolved_unknown,
            )

        self.store.update_schedule_state(
            sid,
            lambda e: (
                e.setdefault("completed_slots", {}).__setitem__(
                    f"{day_iso}:verify", {"status": stage_status, "finished_at": time.time()}
                ),
                e.__setitem__(
                    "last_run",
                    {"date": day_iso, "stage": "verify", "status": stage_status, "ts": time.time()},
                ),
            ),
        )

        icon = "🏁" if stage_status == "SUCCESS" else "🛑"
        summary_msg = (
            f"{icon} [{schedule['name']}] {day_iso} 巡检完成："
            f"通过 {passed} / 警告 {warnings} / 失败 {failed} / 未知 {unknown}（共 {len(rows)} 家）"
        )
        abnormal_lines = [
            f"- {r['broker']}({r['conclusion']}): {'；'.join(r['notes'][:2])}"
            for r in rows
            if r["conclusion"] != "PASS" and r.get("notes")
        ]
        if abnormal_lines:
            summary_msg += "\n" + "\n".join(abnormal_lines)

        # Always push the summary image to the summary route, even when the
        # run is abnormal: alerts use a separate route (often a personal email
        # that does not accept images), so sending the image as an alert used
        # to silently fail and the summary group got nothing. Abnormal runs
        # additionally send the text alert to the alert route.
        preview_dir = self._preview_dir(sid, day_iso)
        image_path = report_png if report_png.exists() else None
        if image_path is not None:
            await notifier.send(
                message="",
                image_path=image_path,
                alert=False,
                preview_dir=preview_dir,
            )
        else:
            logger.warning("⚠️ 巡检汇总图片不存在，无法推送图片：%s", report_png)
        if stage_status != "SUCCESS":
            await notifier.send(
                message=summary_msg,
                image_path=None,
                alert=True,
                preview_dir=preview_dir,
            )
        return {
            "status": stage_status,
            "stage": "verify",
            "date": day_iso,
            "report": report_info,
            "summary": {"passed": passed, "warnings": warnings, "failed": failed, "unknown": unknown},
        }


def split_broker_workflow(
    registry: WorkflowRegistry,
    *,
    source_workflow_id: str = BROKER_WORKFLOW_ID,
    source_version: Optional[int] = None,
    place_id: str = "broker-morning-place",
    cancel_id: str = "broker-morning-cancel",
    verify_id: str = "broker-morning-verify",
    activate: bool = False,
) -> dict[str, Any]:
    """Derive 3 staged workflows (place / cancel / verify) from an existing broker inspection macro."""
    meta = registry.inspect(source_workflow_id, source_version)
    macro = json.loads(Path(meta["macro_path"]).read_text(encoding="utf-8"))
    actions: list[dict[str, Any]] = copy.deepcopy(macro.get("actions") or [])

    def _find_idx(pred: Callable[[dict[str, Any]], bool], start: int = 0) -> int:
        for idx in range(start, len(actions)):
            if pred(actions[idx]):
                return idx
        raise ValueError("Source workflow does not contain expected broker inspection landmark")

    start_idx = _find_idx(lambda a: a.get("action_type") == "start_app")
    session_idx = _find_idx(lambda a: a.get("action_type") == "ensure_broker_session")
    pending_idx = _find_idx(
        lambda a: a.get("action_type") == "verify_order_status" and a.get("phase") == "pending"
    )
    cancel_tab_idx = _find_idx(
        lambda a: a.get("action_type") == "tap_selector"
        and (a.get("selector") or {}).get("text") == "撤单"
    )
    cancel_order_idx = _find_idx(lambda a: a.get("action_type") == "cancel_active_order")
    cancel_confirm_idx = _find_idx(
        lambda a: a.get("action_type") == "tap_selector" and a.get("risk") == "high",
        start=cancel_order_idx + 1,
    )
    cancelled_verify_idx = _find_idx(
        lambda a: a.get("action_type") == "verify_order_status" and a.get("phase") == "cancelled"
    )
    holdings_tab_idx = _find_idx(
        lambda a: a.get("action_type") == "tap_selector"
        and (a.get("selector") or {}).get("text") == "持仓",
        start=cancelled_verify_idx + 1,
    )
    funds_post_idx = _find_idx(
        lambda a: a.get("action_type") == "verify_money_sum"
        and (a.get("evidence_role") == "funds_post" or a.get("label") == "post_cancel_funds_check"),
        start=holdings_tab_idx,
    )
    stop_action = next(
        (copy.deepcopy(a) for a in reversed(actions) if a.get("action_type") == "stop_app"),
        None,
    )

    # Stage 1: Place (identical proven cold-start sequence up through pending status check + stop_app)
    place_actions = copy.deepcopy(actions[: pending_idx + 1])
    if stop_action is not None:
        place_actions.append(stop_action)

    # Stage 2: Fast Cancel (warm start, switch broker, open 撤单, cancel + confirm, brief wait)
    warm_start = copy.deepcopy(actions[start_idx])
    warm_start["cold_start"] = False
    warm_start["settle_seconds"] = 3.0
    fast_session = copy.deepcopy(actions[session_idx])
    fast_session["settle_seconds"] = 0.8
    fast_session["login_settle_seconds"] = 2.0
    fast_session["login_settle_polls"] = 15
    cancel_tab = copy.deepcopy(actions[cancel_tab_idx])
    cancel_tab.pop("evidence_role", None)
    # After ensure_broker_session, the app may land on the account overview page
    # (menu_withdrawal_text) rather than a subpage top bar (btn); match by text
    # only and drop subpage coordinates so both layouts resolve uniquely.
    cancel_tab_text = str((cancel_tab.get("selector") or {}).get("text") or "撤单")
    cancel_tab["selector"] = {"text": cancel_tab_text}
    cancel_tab.pop("x", None)
    cancel_tab.pop("y", None)
    cancel_order = copy.deepcopy(actions[cancel_order_idx])
    cancel_order["settle_seconds"] = 1.2
    cancel_confirm = copy.deepcopy(actions[cancel_confirm_idx])
    pkg_pre_state = copy.deepcopy(cancel_order.get("pre_state") or {})
    cancel_actions = [
        warm_start,
        fast_session,
        cancel_tab,
        {"action_type": "wait", "duration": 1.5, "pre_state": copy.deepcopy(pkg_pre_state), "intent": "等待撤单列表加载"},
        cancel_order,
        cancel_confirm,
        {
            "action_type": "wait",
            "duration": 1.5,
            "evidence_role": "cancel",
            "pre_state": copy.deepcopy(pkg_pre_state),
            "intent": "撤单提交后短暂等待并留证",
        },
    ]

    # Stage 3: Read-only Verify (warm start, switch broker, verify cancelled status + post-cancel funds)
    verify_session = copy.deepcopy(actions[session_idx])
    verify_tab = copy.deepcopy(cancel_tab)
    verify_actions = [
        copy.deepcopy(warm_start),
        verify_session,
        verify_tab,
        {
            "action_type": "wait",
            "duration": 2.0,
            "evidence_role": "cancel",
            "pre_state": copy.deepcopy(pkg_pre_state),
            "intent": "等待撤单状态页面刷新",
        },
        copy.deepcopy(actions[cancelled_verify_idx]),
        *copy.deepcopy(actions[holdings_tab_idx : funds_post_idx + 1]),
    ]

    created: dict[str, Any] = {}
    specs = (
        (place_id, "早盘 Stage 1：盘前预埋下单与资金核对", place_actions, {"on_divergence": "recover"}),
        (cancel_id, "早盘 Stage 2：09:15-09:20 极速撤单", cancel_actions, {"on_divergence": "stop"}),
        (verify_id, "早盘 Stage 3：撤单终态与资金核对", verify_actions, {"on_divergence": "recover"}),
    )
    base_policy = copy.deepcopy(meta.get("policy") or {})
    for target_id, title, stage_actions, policy_patch in specs:
        stage_macro = {
            "macro_schema_version": macro.get("macro_schema_version", 2),
            "description": title,
            "goal": title,
            "actions": stage_actions,
        }
        tmp_path = registry.root / f".{target_id}.import.tmp.json"
        tmp_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(json.dumps(stage_macro, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            imported = registry.import_macro(
                tmp_path,
                workflow_id=target_id,
                name=title,
                capabilities=["broker_inspection"],
            )
        finally:
            tmp_path.unlink(missing_ok=True)
        ver = int(imported["version"])
        wf_json = registry.root / target_id / "versions" / f"{ver:04d}" / "workflow.json"
        wf_meta = json.loads(wf_json.read_text(encoding="utf-8"))
        wf_meta["policy"] = {**(wf_meta.get("policy") or {}), **base_policy, **policy_patch}
        wf_json.write_text(json.dumps(wf_meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        report = registry.validate(target_id, ver)
        if not report.valid:
            raise ValueError(f"{target_id} v{ver} validation failed: {report.errors}")
        if activate:
            imported = registry.activate(
                target_id,
                version=ver,
                review_note=f"Derived from {source_workflow_id} v{meta['version']}",
            )
        created[target_id] = {
            "version": ver,
            "status": imported["status"],
            "action_count": len(stage_actions),
        }
    return {
        "source": {"workflow_id": source_workflow_id, "version": meta["version"]},
        "created": created,
    }


def compute_due_slots(
    config: dict[str, Any],
    store: ScheduleStore,
    now: datetime,
) -> list[tuple[str, str]]:
    """Return list of (schedule_id, stage) slots due at `now` that have not yet run today."""
    due: list[tuple[str, str]] = []
    day = now.date()
    day_iso = day.isoformat()
    tz = now.tzinfo

    for sched in config.get("schedules") or []:
        if not sched.get("enabled", True):
            continue
        ok, _ = is_calendar_match(day, sched)
        if not ok:
            continue
        sid = sched["id"]
        state = store.get_schedule_state(sid)
        paused = bool(state.get("paused_for_review"))
        completed = state.get("completed_slots") or {}

        if sched["kind"] == "workflow":
            if paused:
                continue
            slot_key = f"{day_iso}:workflow"
            if slot_key in completed:
                continue
            target = datetime.combine(day, parse_hms(sched["time"]), tzinfo=tz)
            if target <= now < target + timedelta(minutes=15):
                due.append((sid, "all"))
            continue

        stages = sched["stages"]
        if not paused:
            # 0. Optional pre-login, any time before Stage 1 starts
            login_cfg = stages.get("login")
            if login_cfg and f"{day_iso}:login" not in completed:
                login_dt = datetime.combine(day, parse_hms(login_cfg["time"]), tzinfo=tz)
                login_cut = datetime.combine(day, parse_hms(login_cfg["cutoff"]), tzinfo=tz)
                if login_dt <= now < login_cut:
                    due.append((sid, "login"))
                    continue

            # 1. Prewarm before Stage 2 cancel
            prewarm_str = stages["cancel"].get("prewarm_time")
            if prewarm_str and f"{day_iso}:prewarm" not in completed:
                pw_dt = datetime.combine(day, parse_hms(prewarm_str), tzinfo=tz)
                cancel_dt = datetime.combine(day, parse_hms(stages["cancel"]["time"]), tzinfo=tz)
                if pw_dt <= now < cancel_dt:
                    due.append((sid, "prewarm"))
                    continue

            # 2. Stage 1 place
            if f"{day_iso}:place" not in completed:
                place_dt = datetime.combine(day, parse_hms(stages["place"]["time"]), tzinfo=tz)
                place_cut = datetime.combine(day, parse_hms(stages["place"]["cutoff"]), tzinfo=tz)
                if place_dt <= now < place_cut:
                    due.append((sid, "place"))
                    continue

            # 3. Stage 2 cancel (tight window before 09:20)
            if f"{day_iso}:cancel" not in completed:
                cancel_dt = datetime.combine(day, parse_hms(stages["cancel"]["time"]), tzinfo=tz)
                cancel_cut = datetime.combine(day, parse_hms(stages["cancel"]["cutoff"]), tzinfo=tz)
                if cancel_dt <= now < cancel_cut:
                    due.append((sid, "cancel"))
                    continue

        # 4. Stage 3 verify (read-only; still runs today after cancel/place even if cancel paused tomorrow)
        if f"{day_iso}:verify" not in completed:
            verify_cfg = stages["verify"]
            verify_dt = datetime.combine(day, parse_hms(verify_cfg["time"]), tzinfo=tz)
            cancel_done = f"{day_iso}:cancel" in completed
            place_done = f"{day_iso}:place" in completed
            if paused and not (cancel_done or place_done):
                continue
            if (verify_cfg.get("run_after_cancel", True) and cancel_done) or (
                verify_dt <= now < verify_dt + timedelta(minutes=30)
            ):
                due.append((sid, "verify"))
    return due


def _configure_daemon_logging() -> None:
    root_logger = logging.getLogger("mobilerun")
    if root_logger.level == logging.NOTSET or root_logger.level > logging.INFO:
        root_logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    if root_logger.handlers:
        for h in root_logger.handlers:
            if h.formatter is None:
                h.setFormatter(formatter)
    else:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(formatter)
        root_logger.addHandler(handler)
        root_logger.propagate = False


async def _heartbeat_loop(
    store: ScheduleStore,
    config_path: Path,
    started_at: float,
    stop_event: asyncio.Event,
    interval_s: float = 5.0,
) -> None:
    """Keep the daemon heartbeat fresh even while a scheduled stage is executing."""
    while not stop_event.is_set():
        store.write_heartbeat(config_path, started_at)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
        except asyncio.TimeoutError:
            pass


async def run_scheduler_daemon(
    workflows_root: str | Path = "workflows",
    *,
    config_path: str | Path = DEFAULT_SCHEDULES_PATH,
    poll_interval_s: float = 1.0,
) -> None:
    """Single-instance headless scheduler loop for environments without cron/systemd."""
    _configure_daemon_logging()
    runner = ScheduleRunner(workflows_root, config_path=config_path)
    runner.store._ensure_dirs()
    lock = FileLock(str(runner.store.daemon_lock_path))
    try:
        lock.acquire(timeout=0)
    except Timeout as exc:
        raise RuntimeError(
            f"Another mobilerun workflow scheduler is already running ({runner.store.daemon_lock_path})"
        ) from exc

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    started_at = time.time()
    last_mtime: Optional[int] = None
    cached_config = load_schedules_config(config_path)
    logger.info(
        "⏰ MobileRun headless scheduler started (pid=%s, config=%s, schedules=%d)",
        os.getpid(),
        config_path,
        len(cached_config.get("schedules") or []),
    )
    config_file = Path(config_path)
    heartbeat_task = asyncio.create_task(
        _heartbeat_loop(runner.store, config_file, started_at, stop_event)
    )
    try:
        while not stop_event.is_set():
            # Hot-reload config whenever Studio or user edits schedules.yaml.
            cfg_file = config_file
            cur_mtime = cfg_file.stat().st_mtime_ns if cfg_file.is_file() else None
            if cur_mtime != last_mtime:
                try:
                    cached_config = load_schedules_config(config_path)
                    last_mtime = cur_mtime
                    logger.info(
                        "🔄 Reloaded schedule config (%d schedule(s))",
                        len(cached_config.get("schedules") or []),
                    )
                except Exception as exc:
                    logger.error("❌ Invalid schedule config %s: %s", config_path, exc)
                    last_mtime = cur_mtime

            tz = get_timezone(cached_config.get("timezone") or DEFAULT_TIMEZONE)
            now = datetime.now(tz)
            due_slots = compute_due_slots(cached_config, runner.store, now)
            for sid, stage in due_slots:
                if stop_event.is_set():
                    break
                logger.info("▶️ Triggering scheduled slot %s [%s] at %s", sid, stage, now.isoformat())
                try:
                    res = await runner.run_schedule(sid, stage=stage)
                    logger.info("🏁 Scheduled slot %s [%s] finished: %s", sid, stage, res.get("status"))
                except Exception as exc:
                    logger.error(
                        "🛑 Scheduled slot %s [%s] crashed: %s: %s",
                        sid,
                        stage,
                        type(exc).__name__,
                        exc,
                    )

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=poll_interval_s)
            except asyncio.TimeoutError:
                pass
    finally:
        stop_event.set()
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Scheduler heartbeat loop failed during shutdown")
        runner.store.clear_heartbeat()
        lock.release()
        logger.info("⏹️ MobileRun headless scheduler stopped (pid=%s)", os.getpid())
