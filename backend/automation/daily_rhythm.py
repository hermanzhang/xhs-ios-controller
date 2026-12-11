from __future__ import annotations

import asyncio
import math
import random
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import select

from backend.core.mobile_driver import driver_xhs_app_id, is_xhs_app_id
from backend.core.device_manager import DeviceManager
from backend.database import get_session
from backend.models.orm import AppSetting, BrowseRule, Device, DeviceRhythmState, PublishTask, RhythmSessionLog


def _local_tz():
    return datetime.now().astimezone().tzinfo


def _parse_hm(hm: str, fallback: tuple[int, int] = (0, 0)) -> dtime:
    try:
        hh, mm = (hm or "").strip().split(":")
        return dtime(hour=max(0, min(23, int(hh))), minute=max(0, min(59, int(mm))))
    except Exception:
        return dtime(hour=fallback[0], minute=fallback[1])


def is_in_time_window(now_hm: str, start_hm: str, end_hm: str) -> bool:
    """Return True if now_hm lies inside [start_hm, end_hm), supporting overnight windows."""
    if not start_hm or not end_hm or start_hm == end_hm:
        return False
    if start_hm < end_hm:
        return start_hm <= now_hm < end_hm
    return now_hm >= start_hm or now_hm < end_hm


def effective_curfew_bounds(now_local: datetime, setting: AppSetting) -> tuple[str, str]:
    """Apply optional weekend morning extension (Sat/Sun wake later naturally)."""
    curfew_s = setting.curfew_start or "00:00"
    curfew_e = setting.curfew_end or "10:00"
    offset = max(0, int(getattr(setting, "weekend_offset_minutes", 0) or 0))
    if offset > 0 and now_local.weekday() >= 5:
        base_t = _parse_hm(curfew_e, (10, 0))
        shifted = datetime.combine(now_local.date(), base_t) + timedelta(minutes=offset)
        if shifted.hour >= 14:
            shifted = shifted.replace(hour=13, minute=59)
        curfew_e = shifted.strftime("%H:%M")
    return curfew_s, curfew_e


async def exit_xhs_to_home_safe(
    driver: Any,
    *,
    setting: AppSetting | None = None,
    force_terminate: bool = False,
) -> bool:
    """Safely return a real iPhone to the Home screen (and terminate XHS during night curfew) to avoid foreground idling."""
    from backend.core.virtual_device import VirtualDeviceSession

    if driver is None or isinstance(driver, VirtualDeviceSession) or not hasattr(driver, "press_home"):
        return False
    in_curfew = False
    try:
        eff_setting = setting
        if eff_setting is None:
            async with get_session() as db:
                eff_setting = await db.get(AppSetting, 1)
        if eff_setting and bool(getattr(eff_setting, "daily_rhythm_enabled", True)):
            now_local = datetime.now().astimezone()
            curfew_s, curfew_e = effective_curfew_bounds(now_local, eff_setting)
            in_curfew = is_in_time_window(now_local.strftime("%H:%M"), curfew_s, curfew_e)
    except Exception:
        in_curfew = False

    try:
        await driver.press_home()
        if (force_terminate or in_curfew) and hasattr(driver, "terminate_app"):
            await driver.terminate_app(driver_xhs_app_id(driver))
        return True
    except Exception:
        return False


def to_local(dt: datetime) -> datetime:
    tz = _local_tz()
    aware = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return aware.astimezone(tz)


def today_local_bounds_utc(now_local: datetime | None = None) -> tuple[datetime, datetime]:
    cur = now_local or datetime.now().astimezone()
    start_local = cur.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def _sbool(setting: Any, attr: str, default: bool) -> bool:
    val = getattr(setting, attr, None)
    return default if val is None else bool(val)


def _sint(setting: Any, attr: str, default: int) -> int:
    val = getattr(setting, attr, None)
    return default if val is None else int(val)


def _sstr(setting: Any, attr: str, default: str) -> str:
    val = getattr(setting, attr, None)
    return default if (val is None or str(val).strip() == "") else str(val).strip()


@dataclass(slots=True)
class GoldenSlotSpec:
    slot_key: str
    name: str
    start_hm: str
    end_hm: str
    weight: int
    allow_curfew_wake: bool = False


@dataclass(slots=True)
class GoldenSchedulePlan:
    scheduled_utc: datetime
    window_expires_utc: datetime
    slot_key: str
    slot_name: str
    slot_start_local: datetime
    slot_end_local: datetime


def get_golden_slots(setting: Any, *, include_disabled: bool = False) -> list[GoldenSlotSpec]:
    """Return configured golden publish slots ordered chronologically by daily start time."""
    raw = [
        (
            _sbool(setting, "golden_slot_3_enabled", True),
            GoldenSlotSpec(
                slot_key="slot_3",
                name="早班晨发档",
                start_hm=_sstr(setting, "golden_slot_3_start", "06:15"),
                end_hm=_sstr(setting, "golden_slot_3_end", "06:50"),
                weight=max(1, _sint(setting, "golden_slot_3_weight", 20)),
                allow_curfew_wake=_sbool(setting, "golden_slot_3_allow_curfew_wake", True),
            ),
        ),
        (
            _sbool(setting, "golden_slot_1_enabled", True),
            GoldenSlotSpec(
                slot_key="slot_1",
                name="午休高峰第 1 档",
                start_hm=_sstr(setting, "golden_slot_1_start", "12:05"),
                end_hm=_sstr(setting, "golden_slot_1_end", "13:15"),
                weight=max(1, _sint(setting, "golden_slot_1_weight", 35)),
                allow_curfew_wake=False,
            ),
        ),
        (
            _sbool(setting, "golden_slot_2_enabled", True),
            GoldenSlotSpec(
                slot_key="slot_2",
                name="晚间流量第 2 档",
                start_hm=_sstr(setting, "golden_slot_2_start", "18:45"),
                end_hm=_sstr(setting, "golden_slot_2_end", "20:30"),
                weight=max(1, _sint(setting, "golden_slot_2_weight", 45)),
                allow_curfew_wake=False,
            ),
        ),
    ]
    slots = [spec for enabled, spec in raw if (enabled or include_disabled)]
    if not slots:
        slots = [raw[1][1], raw[2][1]]
    slots.sort(key=lambda s: (_parse_hm(s.start_hm, (12, 0)), s.slot_key))
    return slots


def _slot_bounds_for_day(slot: GoldenSlotSpec, target_day: date, tz: Any) -> tuple[datetime, datetime]:
    s_dt = datetime.combine(target_day, _parse_hm(slot.start_hm, (12, 5)), tzinfo=tz)
    e_dt = datetime.combine(target_day, _parse_hm(slot.end_hm, (13, 15)), tzinfo=tz)
    if e_dt <= s_dt:
        e_dt += timedelta(days=1)
    return s_dt, e_dt


def _slot_allowed_by_curfew(slot: GoldenSlotSpec, s_dt: datetime, setting: AppSetting) -> bool:
    if slot.allow_curfew_wake:
        return True
    curfew_s, curfew_e = effective_curfew_bounds(s_dt, setting)
    return not is_in_time_window(slot.start_hm, curfew_s, curfew_e)


def _subtract_interval(
    intervals: list[tuple[datetime, datetime]], bad_l: datetime, bad_r: datetime, min_span_sec: int = 45
) -> list[tuple[datetime, datetime]]:
    out: list[tuple[datetime, datetime]] = []
    for a, b in intervals:
        if bad_r <= a or bad_l >= b:
            out.append((a, b))
            continue
        if a < bad_l and (bad_l - a).total_seconds() >= min_span_sec:
            out.append((a, bad_l))
        if bad_r < b and (b - bad_r).total_seconds() >= min_span_sec:
            out.append((bad_r, b))
    return out


def _valid_sampling_ranges(
    s_dt: datetime,
    e_dt: datetime,
    now_local: datetime,
    existing_local: list[datetime],
    *,
    in_window_random: bool,
    min_gap_minutes: int,
    force_different_from: datetime | None = None,
) -> list[tuple[datetime, datetime]]:
    if e_dt <= now_local + timedelta(seconds=35):
        return []
    if any(s_dt <= dt <= e_dt for dt in existing_local):
        return []

    slot_sec = max(60.0, (e_dt - s_dt).total_seconds())
    pad_start = min(120, int(slot_sec * 0.08))
    pad_end = min(300, max(45, int(slot_sec * 0.10)))

    if now_local < s_dt:
        low = s_dt + timedelta(seconds=pad_start)
        high = e_dt - timedelta(seconds=pad_end)
    else:
        if in_window_random:
            low = max(s_dt + timedelta(seconds=pad_start), now_local + timedelta(seconds=90))
            high = e_dt - timedelta(seconds=min(180, pad_end))
            if low > high:
                tail_low = now_local + timedelta(seconds=15)
                tail_high = e_dt - timedelta(seconds=35)
                if tail_low <= tail_high:
                    low, high = tail_low, tail_high
                else:
                    return []
        else:
            low = now_local + timedelta(seconds=15)
            high = min(e_dt - timedelta(seconds=35), now_local + timedelta(seconds=75))
            if low > high:
                return []

    if low > high:
        high = low

    intervals = [(low, high)]
    gap_sec = max(0, min_gap_minutes) * 60
    if gap_sec > 0:
        for dt in existing_local:
            intervals = _subtract_interval(
                intervals,
                dt - timedelta(seconds=gap_sec),
                dt + timedelta(seconds=gap_sec),
                min_span_sec=45,
            )
            if not intervals:
                return []

    if force_different_from is not None:
        total_span = sum((b - a).total_seconds() for a, b in intervals)
        if total_span >= 180:
            trimmed = _subtract_interval(
                intervals,
                force_different_from - timedelta(seconds=60),
                force_different_from + timedelta(seconds=60),
                min_span_sec=30,
            )
            if trimmed:
                intervals = trimmed
    return intervals


def _sample_from_intervals(intervals: list[tuple[datetime, datetime]], rng: random.Random) -> datetime:
    spans = [max(1, int((b - a).total_seconds()) + 1) for a, b in intervals]
    chosen_idx = rng.choices(range(len(intervals)), weights=spans, k=1)[0]
    a, b = intervals[chosen_idx]
    span_sec = max(0, int((b - a).total_seconds()))
    return a + timedelta(seconds=rng.randint(0, span_sec)) if span_sec > 0 else a


def assign_golden_publish_plan(
    now_local: datetime,
    setting: AppSetting,
    existing_publish_times_local: list[datetime],
    *,
    force_different_from: datetime | None = None,
    rng: random.Random | None = None,
) -> GoldenSchedulePlan:
    """
    Pick an open golden publish slot (supporting morning 06:15-06:50, lunch, evening)
    with weighted slot choice, full continuous-second randomness inside the remaining
    window, minimum inter-post spacing, and strict window expiration metadata.
    """
    rnd = rng or random
    tz = now_local.tzinfo or _local_tz()
    daily_cap = max(1, _sint(setting, "daily_publish_limit", 2))
    pick_mode = _sstr(setting, "golden_slot_pick_mode", "weighted_random")
    in_window_random = _sbool(setting, "golden_in_window_random", True)
    min_gap_min = max(0, _sint(setting, "publish_min_gap_minutes", 90))
    slots = get_golden_slots(setting)

    for day_offset in range(0, 14):
        target_day: date = (now_local + timedelta(days=day_offset)).date()
        day_count = sum(1 for dt in existing_publish_times_local if dt.date() == target_day)
        if day_count >= daily_cap:
            continue

        candidates: list[tuple[GoldenSlotSpec, datetime, datetime, list[tuple[datetime, datetime]]]] = []
        for slot in slots:
            s_dt, e_dt = _slot_bounds_for_day(slot, target_day, tz)
            if not _slot_allowed_by_curfew(slot, s_dt, setting):
                continue
            intervals = _valid_sampling_ranges(
                s_dt,
                e_dt,
                now_local,
                existing_publish_times_local,
                in_window_random=in_window_random,
                min_gap_minutes=min_gap_min,
                force_different_from=force_different_from,
            )
            if intervals:
                candidates.append((slot, s_dt, e_dt, intervals))

        if not candidates:
            continue

        if pick_mode == "weighted_random" and len(candidates) > 1:
            weights = [max(1, c[0].weight) for c in candidates]
            chosen_slot, s_dt, e_dt, intervals = rnd.choices(candidates, weights=weights, k=1)[0]
        else:
            chosen_slot, s_dt, e_dt, intervals = candidates[0]

        chosen_local = _sample_from_intervals(intervals, rnd)
        expires_local = max(chosen_local + timedelta(seconds=30), e_dt - timedelta(seconds=45))
        return GoldenSchedulePlan(
            scheduled_utc=chosen_local.astimezone(timezone.utc),
            window_expires_utc=expires_local.astimezone(timezone.utc),
            slot_key=chosen_slot.slot_key,
            slot_name=chosen_slot.name,
            slot_start_local=s_dt,
            slot_end_local=e_dt,
        )

    fallback_local = now_local + timedelta(minutes=30)
    return GoldenSchedulePlan(
        scheduled_utc=fallback_local.astimezone(timezone.utc),
        window_expires_utc=(fallback_local + timedelta(minutes=30)).astimezone(timezone.utc),
        slot_key="fallback",
        slot_name="顺延待发",
        slot_start_local=fallback_local,
        slot_end_local=fallback_local + timedelta(minutes=30),
    )


def assign_golden_publish_time(
    now_local: datetime,
    setting: AppSetting,
    existing_publish_times_local: list[datetime],
) -> datetime:
    """Backward-compatible wrapper returning the scheduled UTC timestamp."""
    return assign_golden_publish_plan(now_local, setting, existing_publish_times_local).scheduled_utc


def is_curfew_wake_golden_time(now_local: datetime, setting: AppSetting) -> GoldenSlotSpec | None:
    """Return active slot if now_local falls inside an enabled allow_curfew_wake golden slot."""
    tz = now_local.tzinfo or _local_tz()
    for slot in get_golden_slots(setting):
        if not slot.allow_curfew_wake:
            continue
        for delta_days in (0, -1):
            s_dt, e_dt = _slot_bounds_for_day(slot, (now_local + timedelta(days=delta_days)).date(), tz)
            if s_dt <= now_local <= e_dt:
                return slot
    return None


def _shannon_entropy_bits(bucket_counts: Counter[int]) -> float:
    total = sum(bucket_counts.values())
    if total <= 0:
        return 0.0
    h = 0.0
    for cnt in bucket_counts.values():
        p = cnt / total
        if p > 0:
            h -= p * math.log2(p)
    return round(h, 3)


def benchmark_golden_scheduler(
    setting: AppSetting, *, trials: int = 600, seed: int = 2026
) -> dict[str, Any]:
    """Run offline Monte Carlo benchmark comparing scheduling strategies across safety & entropy metrics."""
    rng = random.Random(seed)
    tz = _local_tz()
    base_day = date(2026, 12, 1)
    slots = get_golden_slots(setting)

    def _in_any_golden(dt_l: datetime) -> bool:
        for sl in slots:
            for d_off in (-1, 0, 1):
                s_dt, e_dt = _slot_bounds_for_day(sl, dt_l.date() + timedelta(days=d_off), tz)
                if s_dt <= dt_l <= e_dt:
                    return True
        return False

    results: dict[str, Any] = {}
    for strategy in ("fixed_cron", "legacy_hold", "blind_24h", "upgraded_golden"):
        cold_leaks = 0
        burst_or_round = 0
        total_executed = 0
        buckets: Counter[int] = Counter()
        deadlock_ratios: list[float] = []

        for _ in range(trials):
            # Sample realistic enqueue times: daytime (40%), inside golden window (40%), evening late (20%)
            r_kind = rng.random()
            if r_kind < 0.40:
                now_min = rng.randint(10 * 60 + 5, 11 * 60 + 55)
            elif r_kind < 0.80:
                sl = rng.choice(slots)
                s_dt, e_dt = _slot_bounds_for_day(sl, base_day, tz)
                span_m = max(1, int((e_dt - s_dt).total_seconds() // 60) - 2)
                now_min = (s_dt + timedelta(minutes=rng.randint(0, span_m))).hour * 60 + (
                    s_dt + timedelta(minutes=rng.randint(0, span_m))
                ).minute
            else:
                now_min = rng.randint(20 * 60 + 35, 23 * 60 + 15)
            now_l = datetime.combine(base_day, dtime(hour=(now_min // 60) % 24, minute=now_min % 60, second=rng.randint(0, 59)), tzinfo=tz)

            # Simulate occasional host sleep / offline delay (20% chance of +75..150 min outage)
            outage_min = rng.randint(75, 150) if rng.random() < 0.20 else 0

            if strategy == "fixed_cron":
                cand = datetime.combine(base_day, dtime(19, 0, 0), tzinfo=tz)
                if cand <= now_l:
                    cand += timedelta(days=1)
                exec_t = cand + timedelta(minutes=outage_min)
                window_len = 105.0
                locked_min = 105.0
            elif strategy == "legacy_hold":
                # Chronological slot 1/2 only, in-window fires in 6..25s, no window expiry guard on outage
                cand = None
                for d_off in (0, 1):
                    d_t = base_day + timedelta(days=d_off)
                    for hm_s, hm_e in ((_sstr(setting, "golden_slot_1_start", "12:05"), _sstr(setting, "golden_slot_1_end", "13:15")), (_sstr(setting, "golden_slot_2_start", "18:45"), _sstr(setting, "golden_slot_2_end", "20:30"))):
                        s_dt = datetime.combine(d_t, _parse_hm(hm_s), tzinfo=tz)
                        e_dt = datetime.combine(d_t, _parse_hm(hm_e), tzinfo=tz)
                        if e_dt <= now_l + timedelta(seconds=30):
                            continue
                        if s_dt <= now_l <= e_dt:
                            cand = now_l + timedelta(seconds=rng.randint(6, 25))
                        else:
                            cand = s_dt + timedelta(minutes=2, seconds=rng.randint(0, max(60, int((e_dt - s_dt).total_seconds()) - 420)))
                        window_len = (e_dt - s_dt).total_seconds() / 60.0
                        locked_min = max(0.0, (cand - s_dt).total_seconds() / 60.0)
                        break
                    if cand is not None:
                        break
                exec_t = (cand or now_l) + timedelta(minutes=outage_min)
            elif strategy == "blind_24h":
                cand = datetime.combine(base_day, dtime(rng.randint(10, 23), rng.randint(0, 59), rng.randint(0, 59)), tzinfo=tz)
                exec_t = cand + timedelta(minutes=outage_min)
                window_len = 105.0
                locked_min = 5.0
            else:
                plan = assign_golden_publish_plan(now_l, setting, [], rng=rng)
                sched_l = to_local(plan.scheduled_utc)
                exp_l = to_local(plan.window_expires_utc)
                wake_t = sched_l + timedelta(minutes=outage_min)
                if wake_t > exp_l:
                    # Strict window guard reschedules instead of firing in cold hours
                    plan2 = assign_golden_publish_plan(wake_t, setting, [], rng=rng)
                    exec_t = to_local(plan2.scheduled_utc)
                    s_len = max(10.0, (plan2.slot_end_local - plan2.slot_start_local).total_seconds() / 60.0)
                else:
                    exec_t = wake_t
                    s_len = max(10.0, (plan.slot_end_local - plan.slot_start_local).total_seconds() / 60.0)
                window_len = s_len
                locked_min = min(window_len, float(_sint(setting, "publish_pre_lock_minutes", 8)))
                cand = sched_l

            total_executed += 1
            if not _in_any_golden(exec_t):
                cold_leaks += 1
            if abs((cand - now_l).total_seconds()) <= 45 or exec_t.second == 0:
                burst_or_round += 1
            buckets[(exec_t.hour * 60 + exec_t.minute) // 5] += 1
            deadlock_ratios.append(min(1.0, locked_min / max(1.0, window_len)))

        results[strategy] = {
            "trials": total_executed,
            "cold_hour_leakage_pct": round(cold_leaks / max(1, total_executed) * 100.0, 2),
            "burst_or_round_tick_pct": round(burst_or_round / max(1, total_executed) * 100.0, 2),
            "shannon_entropy_bits": _shannon_entropy_bits(buckets),
            "unique_5min_buckets": len(buckets),
            "rhythm_deadlock_pct": round(sum(deadlock_ratios) / max(1, len(deadlock_ratios)) * 100.0, 2),
        }
    return results


def pick_adaptive_browse_seconds(setting: AppSetting, past_durations_sec_today: list[int]) -> int:
    """
    Choose a randomized single-session duration whose cumulative daily average strictly stays <= 10 minutes
    (target <= browse_max_minutes, capped at 600s, targeting avg ~ 6-8 min).
    """
    hard_cap_sec = max(60, min(600, int(setting.browse_max_minutes or 10) * 60))
    min_sec = max(60, min(hard_cap_sec, int(setting.browse_min_minutes or 4) * 60))
    avg_cap_sec = min(570, hard_cap_sec)  # Keep mean strictly <= 9.5 min (< 10 min)

    n = len(past_durations_sec_today)
    total = sum(past_durations_sec_today)
    budget_max = (n + 1) * avg_cap_sec - total
    effective_high = max(min_sec, min(hard_cap_sec, budget_max))
    return random.randint(int(min_sec), int(effective_high))


def compute_irregular_rest_seconds(setting: AppSetting) -> int:
    low = max(5, min(int(setting.rest_min_minutes or 45), int(setting.rest_max_minutes or 135))) * 60
    high = max(low, int(setting.rest_max_minutes or 135) * 60)
    return random.randint(low, high)


@dataclass
class DeviceRhythmPlan:
    udid: str
    stage: str = "idle"  # curfew_sleep | resting | waiting_publish | browsing | post_publish_browsing | disabled
    next_open_at: datetime | None = None
    last_exit_at: datetime | None = None
    curfew_home_pressed: bool = False
    curfew_terminated_date: str = ""
    idle_xhs_detected_at: datetime | None = None
    active_browse_type: str = ""  # "" | "free_browse" | "post_publish_browse"
    active_publish_id: int | None = None
    active_browse_started_at: datetime | None = None
    last_handled_publish_id: int = 0
    note: str = "等待调度"

    def to_dict(self) -> dict[str, Any]:
        return {
            "udid": self.udid,
            "stage": self.stage,
            "next_open_at": self.next_open_at.isoformat() if self.next_open_at else None,
            "last_exit_at": self.last_exit_at.isoformat() if self.last_exit_at else None,
            "active_browse_type": self.active_browse_type,
            "last_handled_publish_id": self.last_handled_publish_id,
            "note": self.note,
        }


class DailyRhythmCoordinator:
    """
    Enforces:
    1) 00:00~10:00 strict Xiaohongshu curfew (press Home, no opening/publishing/browsing);
    2) 10:00+ irregular open -> browse (mean <= 10 min) -> press Home rest cycles;
    3) 2/day golden publish windows (12:05-13:15 & 18:45-20:30), waiting for publish success BEFORE browsing.
    """

    def __init__(
        self,
        manager: DeviceManager,
        workers: Any,
        user_sim: Any,
        lock_provider: Callable[[str], asyncio.Lock],
    ) -> None:
        self.manager = manager
        self.workers = workers
        self.user_sim = user_sim
        self._lock_for = lock_provider
        self._running = False
        self._task: asyncio.Task[Any] | None = None
        self.plans: dict[str, DeviceRhythmPlan] = {}

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()

    def _plan_for(self, udid: str) -> DeviceRhythmPlan:
        if udid not in self.plans:
            self.plans[udid] = DeviceRhythmPlan(udid=udid)
        return self.plans[udid]

    async def _loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(12.0)
                await self.run_cycle()
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(5.0)

    async def _save_plan_state(self, plan: DeviceRhythmPlan) -> None:
        """Persist per-device next_open_at & exit state across server restarts."""
        async with get_session() as db:
            row = await db.get(DeviceRhythmState, plan.udid)
            if not row:
                row = DeviceRhythmState(device_udid=plan.udid)
                db.add(row)
            row.stage = plan.stage
            row.next_open_at = plan.next_open_at.astimezone(timezone.utc) if plan.next_open_at else None
            row.last_exit_at = plan.last_exit_at.astimezone(timezone.utc) if plan.last_exit_at else None
            row.last_handled_publish_id = int(plan.last_handled_publish_id or 0)
            row.curfew_terminated_date = plan.curfew_terminated_date or ""
            row.note = (plan.note or "")[:250]
            await db.commit()

    async def _hydrate_plans_from_db(self, udids: list[str]) -> None:
        missing = [u for u in udids if u not in self.plans]
        if not missing:
            return
        async with get_session() as db:
            rows = (
                await db.execute(select(DeviceRhythmState).where(DeviceRhythmState.device_udid.in_(missing)))
            ).scalars().all()
        for r in rows:
            self.plans[r.device_udid] = DeviceRhythmPlan(
                udid=r.device_udid,
                stage=r.stage or "idle",
                next_open_at=to_local(r.next_open_at) if r.next_open_at else None,
                last_exit_at=r.last_exit_at,
                curfew_terminated_date=r.curfew_terminated_date or "",
                last_handled_publish_id=int(r.last_handled_publish_id or 0),
                note=r.note or "等待调度",
            )

    async def run_cycle(self, *, force_udid: str | None = None) -> None:
        now_local = datetime.now().astimezone()
        start_utc, end_utc = today_local_bounds_utc(now_local)

        async with get_session() as db:
            setting = await db.get(AppSetting, 1) or AppSetting(id=1)
            devices = (await db.execute(select(Device))).scalars().all()
            status_map = {d.udid: d.status for d in devices}
            pub_rows = (
                await db.execute(
                    select(PublishTask).where(
                        PublishTask.target_platform == "xiaohongshu",
                        PublishTask.mode == "publish",
                        PublishTask.created_at >= start_utc - timedelta(days=1),
                    )
                )
            ).scalars().all()
            log_rows = (
                await db.execute(
                    select(RhythmSessionLog).where(RhythmSessionLog.started_at >= start_utc)
                )
            ).scalars().all()

        targets = [force_udid] if force_udid else sorted(self.manager.runtimes.keys())
        await self._hydrate_plans_from_db(targets)

        async def _tick_safe(idx: int, udid: str) -> None:
            rt = self.manager.get_runtime(udid)
            if not rt or not rt.wda_ready:
                return
            if status_map.get(udid) in ("offline", "paused_captcha", "error"):
                return
            await self._tick_device(
                udid=udid,
                rt=rt,
                setting=setting,
                now_local=now_local,
                pub_rows=pub_rows,
                log_rows=log_rows,
                device_index=idx,
            )

        await asyncio.gather(*(_tick_safe(idx, u) for idx, u in enumerate(targets)), return_exceptions=True)

    async def _pick_auto_browse_rule(self) -> BrowseRule | None:
        """Select an enabled BrowseRule weighted by rule.weight for scheduled daytime sessions."""
        async with get_session() as db:
            rules = (
                await db.execute(
                    select(BrowseRule)
                    .where(BrowseRule.enabled.is_(True), BrowseRule.use_in_auto_rhythm.is_(True))
                    .order_by(BrowseRule.weight.desc(), BrowseRule.id.asc())
                )
            ).scalars().all()
            if not rules:
                return None
            picked = random.choices(rules, weights=[max(1, int(r.weight or 100)) for r in rules], k=1)[0]
            picked.hit_count = int(picked.hit_count or 0) + 1
            await db.commit()
            await db.refresh(picked)
            return picked

    def _active_golden_window(self, now_local: datetime, setting: AppSetting) -> tuple[bool, datetime | None, datetime | None]:
        tz = now_local.tzinfo or _local_tz()
        day = now_local.date()
        for slot in get_golden_slots(setting):
            for d_off in (0, -1):
                s_dt, e_dt = _slot_bounds_for_day(slot, day + timedelta(days=d_off), tz)
                if s_dt <= now_local <= e_dt:
                    return True, s_dt, e_dt
        return False, None, None

    def _is_curfew_publish_exempt(
        self,
        *,
        now_local: datetime,
        setting: AppSetting,
        udid: str,
        plan: DeviceRhythmPlan,
        dev_pubs: list[PublishTask],
        handled_pub_ids: set[int],
    ) -> bool:
        """Allow morning golden-slot wake publishing & its post-publish browse even inside curfew."""
        if plan.active_browse_type == "post_publish_browse":
            return True
        if any(p.status == "running" for p in dev_pubs) or self._lock_for(udid).locked():
            if is_curfew_wake_golden_time(now_local, setting) is not None:
                return True
        pre_lock_td = timedelta(minutes=max(1, _sint(setting, "publish_pre_lock_minutes", 8)))
        wake_slot = is_curfew_wake_golden_time(now_local, setting)
        if wake_slot is None:
            # Also peek slightly ahead (pre_lock_td) so waiting_publish wakes cleanly right before slot start
            tz = now_local.tzinfo or _local_tz()
            for slot in get_golden_slots(setting):
                if not slot.allow_curfew_wake:
                    continue
                s_dt, e_dt = _slot_bounds_for_day(slot, now_local.date(), tz)
                if (s_dt - pre_lock_td) <= now_local <= e_dt:
                    wake_slot = slot
                    break
        if wake_slot is not None:
            for p in dev_pubs:
                if p.status != "queued":
                    continue
                sched_l = to_local(p.scheduled_at) if p.scheduled_at else now_local
                if (sched_l - pre_lock_td) <= now_local:
                    return True
        now_utc = datetime.now(timezone.utc)
        for p in dev_pubs:
            if p.status != "completed" or p.completed_at is None:
                continue
            if p.id in handled_pub_ids or p.id == plan.last_handled_publish_id:
                continue
            comp_utc = p.completed_at if p.completed_at.tzinfo else p.completed_at.replace(tzinfo=timezone.utc)
            comp_l = to_local(comp_utc)
            if comp_l.date() == now_local.date() and (now_utc - comp_utc).total_seconds() <= 1800:
                if is_curfew_wake_golden_time(comp_l, setting) is not None:
                    return True
        return False

    async def _enforce_idle_foreground_watchdog(
        self,
        *,
        udid: str,
        rt: Any,
        plan: DeviceRhythmPlan,
        setting: AppSetting,
        in_curfew: bool,
        max_idle_seconds: int = 120,
    ) -> bool:
        """
        Ensure Xiaohongshu never stays idling in the foreground during resting/curfew states.
        Uses lightweight WDA activeAppInfo (no screenshots/XML) and applies a 2-minute grace period in daytime.
        """
        from backend.core.virtual_device import VirtualDeviceSession

        if isinstance(rt.driver, VirtualDeviceSession) or not hasattr(rt.driver, "active_app_bundle_id"):
            return False
        if self._lock_for(udid).locked():
            plan.idle_xhs_detected_at = None
            return False
        worker = self.workers.workers.get(udid)
        if worker and worker.is_running:
            plan.idle_xhs_detected_at = None
            return False
        sess = self.user_sim.sessions.get(udid)
        if sess and sess.running:
            plan.idle_xhs_detected_at = None
            return False

        active_bundle = await rt.driver.active_app_bundle_id()
        if not is_xhs_app_id(active_bundle):
            plan.idle_xhs_detected_at = None
            return False

        now_utc = datetime.now(timezone.utc)
        if in_curfew:
            ok = await exit_xhs_to_home_safe(rt.driver, setting=setting, force_terminate=True)
            if ok:
                plan.idle_xhs_detected_at = None
                plan.last_exit_at = now_utc
                await self._save_plan_state(plan)
            return ok

        if plan.idle_xhs_detected_at is None:
            plan.idle_xhs_detected_at = now_utc
            return False

        if (now_utc - plan.idle_xhs_detected_at).total_seconds() >= max_idle_seconds:
            ok = await exit_xhs_to_home_safe(rt.driver, setting=setting)
            if ok:
                plan.idle_xhs_detected_at = None
                plan.last_exit_at = now_utc
                plan.note = "空闲前台看门狗：检测到小红书停滞超过 2 分钟，已自动退回桌面防风控"
                rt.current_scene = "手机桌面（空闲自动回收）"
                rt.current_action = plan.note
                await self._save_plan_state(plan)
                return True
        return False

    async def _tick_device(
        self,
        *,
        udid: str,
        rt: Any,
        setting: AppSetting,
        now_local: datetime,
        pub_rows: list[PublishTask],
        log_rows: list[RhythmSessionLog],
        device_index: int = 0,
    ) -> None:
        plan = self._plan_for(udid)
        if not setting.daily_rhythm_enabled:
            plan.stage = "disabled"
            plan.note = "全天拟人作息调度已关闭"
            return

        now_hm = now_local.strftime("%H:%M")
        today_str = now_local.strftime("%Y-%m-%d")
        curfew_s, curfew_e = effective_curfew_bounds(now_local, setting)
        in_curfew_now = is_in_time_window(now_hm, curfew_s, curfew_e)

        dev_logs = [lg for lg in log_rows if lg.device_udid == udid and lg.session_type in ("free_browse", "post_publish_browse")]
        past_durations = [int(lg.duration_seconds) for lg in dev_logs if lg.duration_seconds > 0]
        handled_pub_ids = {int(lg.related_publish_task_id) for lg in dev_logs if lg.related_publish_task_id}
        dev_pubs = [p for p in pub_rows if p.device_udid == udid]

        curfew_exempt = in_curfew_now and self._is_curfew_publish_exempt(
            now_local=now_local,
            setting=setting,
            udid=udid,
            plan=plan,
            dev_pubs=dev_pubs,
            handled_pub_ids=handled_pub_ids,
        )

        # 1. Strict Night Curfew Lock (00:00 ~ 10:00 + weekend offset), yielding only to manual rules or active morning golden wake
        if in_curfew_now and not curfew_exempt:
            sess = self.user_sim.sessions.get(udid)
            if sess and sess.running:
                if getattr(sess, "is_manual", False):
                    # Explicit user manual trigger runs to completion without automatic curfew kill;
                    # curfew_home_pressed stays False so next tick returns phone to sleep once it ends.
                    plan.stage = "manual_browsing"
                    plan.curfew_home_pressed = False
                    plan.note = f"人工触发规则运行中（不受 {curfew_s}~{curfew_e} 自动宵禁打断）：{sess.message}"
                    rt.monitor_stage = "browsing"
                    rt.current_action = sess.message
                    return
                await self.user_sim.stop_sessions([udid], wait_cleanup=True)

            plan.stage = "curfew_sleep"
            plan.next_open_at = None
            plan.note = f"夜间宵禁时段 ({curfew_s}~{curfew_e})，严禁打开小红书（已清后台退回桌面）"
            worker = self.workers.workers.get(udid)
            if worker and worker.is_running:
                await self.workers.stop_device(udid, status="online", action_label=plan.note)
            if (not plan.curfew_home_pressed or plan.curfew_terminated_date != today_str) and not self._lock_for(udid).locked():
                try:
                    await rt.driver.press_home()
                    await rt.driver.terminate_app(driver_xhs_app_id(rt.driver))
                    plan.curfew_home_pressed = True
                    plan.curfew_terminated_date = today_str
                    plan.last_exit_at = datetime.now(timezone.utc)
                except Exception:
                    pass
                await self._save_plan_state(plan)
            else:
                # Re-enforce curfew if XHS was re-opened manually during curfew hours
                await self._enforce_idle_foreground_watchdog(
                    udid=udid, rt=rt, plan=plan, setting=setting, in_curfew=True
                )
            rt.monitor_stage = "sleeping"
            rt.current_scene = f"手机桌面（{curfew_s}-{curfew_e} 休眠）"
            rt.current_action = plan.note
            return

        plan.curfew_home_pressed = False

        # 2. Check if managed browse session just completed -> optional fragmented reply pass -> home/cold exit -> rest
        sess = self.user_sim.sessions.get(udid)
        if sess and sess.running:
            plan.stage = plan.active_browse_type or "browsing"
            plan.note = sess.message
            return

        if plan.active_browse_type and sess and not sess.running:
            btype = plan.active_browse_type
            pub_id = plan.active_publish_id
            started = plan.active_browse_started_at or sess.started_at
            plan.active_browse_type = ""
            plan.active_publish_id = None
            plan.active_browse_started_at = None

            elapsed = max(1, int((datetime.now(timezone.utc) - (started if started.tzinfo else started.replace(tzinfo=timezone.utc))).total_seconds()))
            elapsed = min(elapsed, sess.duration_seconds + 30)

            reply_summary = ""
            if bool(getattr(setting, "fragment_reply_in_rhythm", True)) and not self._lock_for(udid).locked():
                try:
                    async with self._lock_for(udid):
                        w = self.workers.get_or_create(udid)
                        if not w.is_running:
                            res_pass = await w.run_fragmented_inbox_pass(max_steps=4, max_replies=2)
                            if res_pass.get("replied", 0) > 0:
                                reply_summary = f" · 顺手回复 {res_pass['replied']} 条互动"
                except Exception:
                    pass

            async with get_session() as db:
                db.add(
                    RhythmSessionLog(
                        device_udid=udid,
                        session_type=btype,
                        related_publish_task_id=pub_id,
                        duration_seconds=elapsed,
                        notes_viewed=sess.notes_viewed,
                        creators_visited=sess.creators_visited,
                        detail=f"{sess.message}{reply_summary}"[:250],
                        started_at=started,
                        ended_at=datetime.now(timezone.utc),
                    )
                )
                await db.commit()

            cold_pct = max(0, min(100, int(getattr(setting, "cold_exit_probability_pct", 25) or 0)))
            did_cold = False
            home_ok = False
            try:
                if not self._lock_for(udid).locked():
                    await rt.driver.press_home()
                    home_ok = True
                    if cold_pct > 0 and random.randint(1, 100) <= cold_pct:
                        await rt.driver.terminate_app(driver_xhs_app_id(rt.driver))
                        did_cold = True
            except Exception:
                home_ok = False
            if not home_ok:
                # Mark immediately so the idle foreground watchdog retries on the next cycle
                plan.idle_xhs_detected_at = datetime.now(timezone.utc) - timedelta(seconds=120)

            rest_sec = compute_irregular_rest_seconds(setting)
            stagger_sec = max(0, int(getattr(setting, "multi_device_stagger_minutes", 20) or 0)) * device_index * 60
            plan.next_open_at = now_local + timedelta(seconds=rest_sec + stagger_sec)
            plan.last_exit_at = datetime.now(timezone.utc)
            plan.stage = "curfew_sleep" if in_curfew_now else "resting"
            exit_mode_label = "清后台冷退出回桌面" if did_cold else "退回桌面热挂起"
            if in_curfew_now:
                plan.note = f"晨发及发后留存浏览完成（{round(elapsed / 60, 1)} 分钟{reply_summary}），已{exit_mode_label}继续休眠至 {curfew_e}"
            else:
                plan.note = f"刚结束刷小红书（{round(elapsed / 60, 1)} 分钟{reply_summary}），已{exit_mode_label}休息至 {plan.next_open_at.strftime('%H:%M')}"
            await self._save_plan_state(plan)
            rt.monitor_stage = "sleeping"
            rt.current_scene = f"手机桌面（{curfew_s}-{curfew_e} 休眠）" if in_curfew_now else "手机桌面（不规律休息中）"
            rt.current_action = plan.note
            return

        # 3. Publish window priority: only lock inside pre_lock_minutes before scheduled_at so long windows stay natural
        in_golden, g_start, g_end = self._active_golden_window(now_local, setting)
        pre_lock_td = timedelta(minutes=max(1, _sint(setting, "publish_pre_lock_minutes", 8)))
        has_running_pub = any(p.status == "running" for p in dev_pubs) or self._lock_for(udid).locked()
        has_due_golden_pub = False
        if in_golden and g_start and g_end:
            for p in dev_pubs:
                if p.status != "queued":
                    continue
                sched_l = to_local(p.scheduled_at) if p.scheduled_at else now_local
                exp_l = to_local(p.window_expires_at) if getattr(p, "window_expires_at", None) else g_end
                if (sched_l - pre_lock_td) <= now_local <= max(g_end, exp_l) + timedelta(minutes=1):
                    has_due_golden_pub = True
                    break

        if has_running_pub or has_due_golden_pub:
            plan.stage = "waiting_publish"
            plan.note = "临近黄金发布时刻，待机等待发布完成再触发真人刷小红书"
            rt.current_action = plan.note
            return

        # Did a publish succeed today (especially in current golden slot / last 25 min) without post-publish browse yet?
        now_utc = datetime.now(timezone.utc)
        for p in sorted(dev_pubs, key=lambda x: x.id, reverse=True):
            if p.status != "completed" or p.completed_at is None:
                continue
            if p.id in handled_pub_ids or p.id == plan.last_handled_publish_id:
                continue
            comp_utc = p.completed_at if p.completed_at.tzinfo else p.completed_at.replace(tzinfo=timezone.utc)
            comp_local = to_local(comp_utc)
            if comp_local.date() != now_local.date():
                continue
            if (now_utc - comp_utc).total_seconds() < 15:
                plan.stage = "waiting_publish"
                plan.note = f"笔记《{p.title[:10]}》刚发布完成，等待 15s 缓冲后开始真人浏览"
                return
            if (now_utc - comp_utc).total_seconds() <= 1800:
                dur_sec = pick_adaptive_browse_seconds(setting, past_durations)
                rule = await self._pick_auto_browse_rule()
                plan.last_handled_publish_id = p.id
                plan.active_browse_type = "post_publish_browse"
                plan.active_publish_id = p.id
                plan.active_browse_started_at = now_utc
                plan.stage = "post_publish_browsing"
                rule_tag = f"· 规则[{rule.name}]" if rule else ""
                plan.note = f"发布成功！启动 {round(dur_sec / 60, 1)} 分钟发布后真人留存刷小红书{rule_tag}"
                await self.user_sim.start_sessions(
                    udids=[udid],
                    duration_seconds=dur_sec,
                    keyword=(rule.search_keywords if rule and rule.search_keywords else "AI穿搭,冬日大衣,显瘦搭配"),
                    min_stay_sec=int(rule.min_stay_sec) if rule else 8,
                    max_stay_sec=int(rule.max_stay_sec) if rule else 20,
                    visit_creator_profiles=bool(rule.visit_creator_profiles) if rule else True,
                    switch_content_modes=bool(rule.switch_content_modes) if rule else True,
                    strict_match=bool(getattr(rule, "strict_match", False)) if rule else False,
                    auto_resume_worker=False,
                    rule_id=rule.id if rule else None,
                    rule_name=rule.name if rule else "",
                    rule_mode=rule.rule_mode if rule else "mixed",
                    search_tab=rule.search_tab if rule else "全部",
                    target_channel=rule.target_channel if rule else "发现",
                    content_category=rule.content_category if rule else "",
                    match_keywords=rule.match_keywords if rule else "",
                )
                return

        # 4. Irregular daytime rest -> wake -> short (<10m avg) browse -> back to desktop
        if in_curfew_now:
            plan.stage = "curfew_sleep"
            plan.note = f"晨间黄金发布/留存已完成，恢复宵禁休眠至 {curfew_e}"
            rt.monitor_stage = "sleeping"
            rt.current_scene = f"手机桌面（{curfew_s}-{curfew_e} 休眠）"
            rt.current_action = plan.note
            await self._enforce_idle_foreground_watchdog(
                udid=udid, rt=rt, plan=plan, setting=setting, in_curfew=True
            )
            return

        if len(dev_logs) >= max(1, int(setting.daily_browse_sessions_limit or 5)):
            plan.stage = "resting"
            plan.note = f"今日已达 {len(dev_logs)} 次开屏浏览目标，手机保持桌面休眠等待黄金发布或明日"
            await self._enforce_idle_foreground_watchdog(
                udid=udid, rt=rt, plan=plan, setting=setting, in_curfew=False
            )
            return

        if plan.next_open_at is None:
            base_delay = random.randint(15, 45) if (len(dev_logs) == 0 and now_hm < "10:45") else random.randint(8, 30)
            stagger_min = max(0, int(getattr(setting, "multi_device_stagger_minutes", 20) or 0)) * device_index
            plan.next_open_at = now_local + timedelta(minutes=base_delay + stagger_min)
            plan.stage = "resting"
            plan.note = f"休整待命中，将于 {plan.next_open_at.strftime('%H:%M')} 不规律打开小红书"
            await self._save_plan_state(plan)
            await self._enforce_idle_foreground_watchdog(
                udid=udid, rt=rt, plan=plan, setting=setting, in_curfew=False
            )
            return

        if now_local < plan.next_open_at:
            await self._enforce_idle_foreground_watchdog(
                udid=udid, rt=rt, plan=plan, setting=setting, in_curfew=False
            )
            return

        if now_local >= plan.next_open_at and not self._lock_for(udid).locked():
            dur_sec = pick_adaptive_browse_seconds(setting, past_durations)
            rule = await self._pick_auto_browse_rule()
            plan.active_browse_type = "free_browse"
            plan.active_publish_id = None
            plan.active_browse_started_at = now_utc
            plan.stage = "browsing"
            rule_tag = f"· 规则[{rule.name}]" if rule else ""
            plan.note = f"已随机唤醒打开小红书，本轮预计刷 {round(dur_sec / 60, 1)} 分钟（全天均值 ≤10 分钟）{rule_tag}"
            await self._save_plan_state(plan)
            await self.user_sim.start_sessions(
                udids=[udid],
                duration_seconds=dur_sec,
                keyword=rule.search_keywords if rule else "",
                min_stay_sec=int(rule.min_stay_sec) if rule else 8,
                max_stay_sec=int(rule.max_stay_sec) if rule else 20,
                visit_creator_profiles=bool(rule.visit_creator_profiles) if rule else True,
                switch_content_modes=bool(rule.switch_content_modes) if rule else True,
                strict_match=bool(getattr(rule, "strict_match", False)) if rule else False,
                auto_resume_worker=False,
                rule_id=rule.id if rule else None,
                rule_name=rule.name if rule else "",
                rule_mode=rule.rule_mode if rule else "mixed",
                search_tab=rule.search_tab if rule else "全部",
                target_channel=rule.target_channel if rule else "发现",
                content_category=rule.content_category if rule else "",
                match_keywords=rule.match_keywords if rule else "",
            )

    async def trigger_wake_now(self, udid: str | None = None, *, bypass_curfew: bool = False) -> dict[str, Any]:
        """Allow manual one-click trigger of the next daytime browse session (checks curfew by default)."""
        now_local = datetime.now().astimezone()
        async with get_session() as db:
            setting = await db.get(AppSetting, 1) or AppSetting(id=1)
        now_hm = now_local.strftime("%H:%M")
        curfew_s, curfew_e = effective_curfew_bounds(now_local, setting)
        if not bypass_curfew and setting.daily_rhythm_enabled and is_in_time_window(
            now_hm, curfew_s, curfew_e
        ):
            raise ValueError(f"当前处于夜间宵禁时段 ({curfew_s}-{curfew_e})，不允许打开小红书")

        target = udid or next((u for u, rt in self.manager.runtimes.items() if rt.wda_ready), None)
        if not target:
            raise ValueError("当前没有在线且 WDA 就绪的设备")

        plan = self._plan_for(target)
        plan.next_open_at = now_local - timedelta(seconds=1)
        await self.run_cycle(force_udid=target)
        return plan.to_dict()
