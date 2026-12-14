"""Map Google Health API payloads onto django-healthdatamodel records.

Mappers cover the beachhead data types:

  steps, active-energy-burned, heart-rate, weight → :class:`RecordInput` (Sample/Interval)
  sleep                                       → list[:class:`RecordInput`] (one per stage)
  exercise                                    → :class:`WorkoutInput`

Plus the secondary set: distance, altitude, floors, active-zone-minutes,
daily-resting-heart-rate, daily-oxygen-saturation, body-fat.

Caveats — Google Health's data model isn't 1:1 with Apple HealthKit (which is what
``healthdatamodel`` schemas mirror):

* Energy: ``active-energy-burned`` (basal-excluded, live since ~Aug 2026) maps
  to ``ActivityMetric.ACTIVE_CALORIES``. ``total-calories`` is deliberately not
  ingested — totals include basal burn, and storing them as ACTIVE inflates
  downstream MET math — but its rollups feed :func:`compute_basal_calories`,
  which derives the daily ``BASAL_CALORIES`` series as total − active.
  (``basal-energy-burned`` exists in the API schema but returns no data for
  Fitbit accounts, probed 2026-08-07.)
* ``HKAltitudeGain`` is a non-standard identifier — Apple HealthKit doesn't have
  a direct analog for cumulative elevation gain over an interval.

The high-level orchestrator is :func:`sync_user`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from healthdatamodel.constants import DataSource
from healthdatamodel.ingest import ingest_records, ingest_workouts
from healthdatamodel.query import SLEEP_TYPE, ActivityMetric, SleepValue
from healthdatamodel.schemas import MetadataEntry, RecordInput, WorkoutInput

from .client import GoogleHealthAPIError, GoogleHealthClient
from .constants import (
    DATA_TYPE_ACTIVE_ENERGY_BURNED,
    DATA_TYPE_ACTIVE_MINUTES,
    DATA_TYPE_ACTIVE_ZONE_MINUTES,
    DATA_TYPE_ACTIVITY_LEVEL,
    DATA_TYPE_ALTITUDE,
    DATA_TYPE_BODY_FAT,
    DATA_TYPE_DAILY_OXYGEN_SATURATION,
    DATA_TYPE_DAILY_RESTING_HEART_RATE,
    DATA_TYPE_DISTANCE,
    DATA_TYPE_EXERCISE,
    DATA_TYPE_FLOORS,
    DATA_TYPE_HEART_RATE,
    DATA_TYPE_HEART_RATE_VARIABILITY,
    DATA_TYPE_HEIGHT,
    DATA_TYPE_OXYGEN_SATURATION,
    DATA_TYPE_SLEEP,
    DATA_TYPE_STEPS,
    DATA_TYPE_WEIGHT,
    ERROR_REASON_ACCOUNT_NOT_LINKED,
    SCOPE_ACTIVITY_AND_FITNESS_READONLY,
    SCOPE_HEALTH_METRICS_AND_MEASUREMENTS_READONLY,
    SCOPE_SLEEP_READONLY,
    SOURCE_NAME,
)
from .models import ConnectionStatus
from .oauth import OAuthError

if TYPE_CHECKING:
    from .models import GoogleHealthConnection

logger = logging.getLogger(__name__)

# Apple HealthKit identifiers not exported as enum members in healthdatamodel.
HK_HEART_RATE = "HKQuantityTypeIdentifierHeartRate"
HK_BODY_MASS = "HKQuantityTypeIdentifierBodyMass"
HK_DISTANCE_WALKING_RUNNING = "HKQuantityTypeIdentifierDistanceWalkingRunning"
HK_FLIGHTS_CLIMBED = "HKQuantityTypeIdentifierFlightsClimbed"
HK_ALTITUDE_GAIN = (
    "HKQuantityTypeIdentifierAltitudeGain"  # non-standard; closest mirror
)
HK_ACTIVE_ZONE_MINUTES = "HKQuantityTypeIdentifierAppleExerciseTime"
HK_RESTING_HEART_RATE = "HKQuantityTypeIdentifierRestingHeartRate"
HK_OXYGEN_SATURATION = "HKQuantityTypeIdentifierOxygenSaturation"
HK_BODY_FAT_PERCENTAGE = "HKQuantityTypeIdentifierBodyFatPercentage"
HK_HEIGHT = "HKQuantityTypeIdentifierHeight"

# Map Google's sleep stage strings → healthdatamodel SleepValue. Two known
# stage taxonomies in the wild:
#   * STAGES sleep type — LIGHT / DEEP / REM / AWAKE / IN_BED (or OUT_OF_BED)
#   * CLASSIC sleep type — only ASLEEP / AWAKE / RESTLESS (no granularity)
# Stage label lives at ``stages[].type`` (not ``stages[].stage``).
_SLEEP_STAGE_MAP: dict[str, str] = {
    "LIGHT": SleepValue.ASLEEP_CORE,
    "DEEP": SleepValue.ASLEEP_DEEP,
    "REM": SleepValue.ASLEEP_REM,
    "AWAKE": SleepValue.AWAKE,
    "IN_BED": SleepValue.IN_BED,
    "UNSPECIFIED": SleepValue.ASLEEP_UNSPECIFIED,
    "OUT_OF_BED": SleepValue.AWAKE,
    # CLASSIC sleep type — coarse-grained
    "ASLEEP": SleepValue.ASLEEP_UNSPECIFIED,
    "RESTLESS": SleepValue.AWAKE,
}


@dataclass
class SyncResult:
    """Per-type counts (and per-type failures) returned by :func:`sync_user`.

    ``errors`` maps a data type (or the basal-calories key) to a short
    ``"ExceptionName: message"`` string when that part of the sync failed.
    A type appears in ``counts`` or ``errors``, never both.

    ``records`` holds the mapped :class:`RecordInput` objects when the caller
    passed ``collect_records=True`` — so points can be computed from the
    in-memory payload instead of reading the (very large) Record table back.
    Only records overlapping the sync window are retained (a hard ceiling of
    one window's worth per data type, even for Sleep whose fetch is
    unbounded), and workouts are not collected (not used by downstream stats).
    """

    counts: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    records: list[RecordInput] = field(default_factory=list)
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = None

    @property
    def total(self) -> int:
        return sum(self.counts.values())


def _parse_dt(value: str | None) -> datetime:
    if not value:
        raise ValueError("missing datetime value")
    # Google returns RFC3339 with Z suffix, e.g. "2026-02-23T13:10:00Z".
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _record_id(data_point: dict[str, Any]) -> str | None:
    # Last segment of "users/{id}/dataTypes/{type}/dataPoints/{record_id}"
    name = data_point.get("name")
    if not name:
        return None
    return name.rsplit("/", 1)[-1]


def _interval_bounds(value: dict[str, Any]) -> tuple[datetime, datetime]:
    interval = value.get("interval") or {}
    return _parse_dt(interval.get("startTime")), _parse_dt(interval.get("endTime"))


def _civil_day_bounds(block: dict[str, Any]) -> tuple[datetime, datetime]:
    """Bounds for a daily-aggregate block carrying only a civil date.

    Live payloads (calibrated 2026-08-06) for ``daily-resting-heart-rate`` and
    ``daily-oxygen-saturation`` have ``{"date": {"year", "month", "day"}}`` —
    no ``interval``, no time, no timezone. We span the UTC day; without a
    UTC offset in the payload the user-local day is unknowable.
    """
    d = block.get("date") or {}
    try:
        day = date(int(d["year"]), int(d["month"]), int(d["day"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("missing civil date value") from exc
    start = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
    return start, start + timedelta(days=1)


def _common_record_fields(data_point: dict[str, Any]) -> dict[str, Any]:
    return {
        "recordId": _record_id(data_point),
        "creationDate": _creation_date(data_point),
        "sourceName": SOURCE_NAME,
    }


def _creation_date(data_point: dict[str, Any]) -> datetime:
    """Pick the best available timestamp for ``Record.creationDate``.

    Google's list response often omits ``updateTime`` — only get-by-id calls
    include it. Fall back to the interval start / sampleTime, then to ``now()``.
    """
    for block in data_point.values():
        if not isinstance(block, dict):
            continue
        if "updateTime" in block:
            return _parse_dt(block["updateTime"])
        interval = block.get("interval")
        if isinstance(interval, dict) and "startTime" in interval:
            return _parse_dt(interval["startTime"])
        sample = block.get("sampleTime")
        if isinstance(sample, dict) and "physicalTime" in sample:
            return _parse_dt(sample["physicalTime"])
        civil = block.get("date")
        if isinstance(civil, dict) and {"year", "month", "day"} <= civil.keys():
            return _civil_day_bounds(block)[0]
    return datetime.now(timezone.utc)


def _sample_instant(block: dict[str, Any]) -> datetime:
    """Resolve the point-in-time for a Sample data type.

    Live payload: ``{"sampleTime": {"physicalTime": "...Z", ...}}``.
    """
    sample_time = block.get("sampleTime") or {}
    return _parse_dt(sample_time.get("physicalTime"))


# Mappers ---------------------------------------------------------------------


def map_steps(data_point: dict[str, Any]) -> RecordInput:
    block = data_point["steps"]
    start, end = _interval_bounds(block)
    return RecordInput(
        **_common_record_fields(data_point),
        startDate=start,
        endDate=end,
        type=str(ActivityMetric.STEPS),
        value=str(block["count"]),
        unit="count",
    )


def map_active_energy_burned(data_point: dict[str, Any]) -> RecordInput:
    """Basal-excluded energy over an Interval (Fitbit "activity calories").

    Live-calibrated 2026-08-07: per-minute intervals with a ``kcal`` number.
    This is Google's own active series, matching Apple ActiveEnergyBurned
    semantics — confirmed by the official Fitbit→Google migration table
    ("activity-only burn, excluding basal rate",
    https://developers.google.com/health — data type mappings). It replaced
    reconstructing active energy as ``total-calories − estimated basal``,
    which a week of side-by-side daily rollups showed overestimating by
    ~430–800 kcal/day.
    """
    block = data_point["activeEnergyBurned"]
    start, end = _interval_bounds(block)
    return RecordInput(
        **_common_record_fields(data_point),
        startDate=start,
        endDate=end,
        type=str(ActivityMetric.ACTIVE_CALORIES),
        value=str(block["kcal"]),
        unit="kcal",
    )


def map_heart_rate(data_point: dict[str, Any]) -> RecordInput:
    block = data_point["heartRate"]
    instant = _sample_instant(block)
    return RecordInput(
        **_common_record_fields(data_point),
        startDate=instant,
        endDate=instant,
        type=HK_HEART_RATE,
        value=str(block["beatsPerMinute"]),
        unit="count/min",
    )


def map_weight(data_point: dict[str, Any]) -> RecordInput:
    block = data_point["weight"]
    instant = _sample_instant(block)
    weight_kg = float(block["weightGrams"]) / 1000.0
    return RecordInput(
        **_common_record_fields(data_point),
        startDate=instant,
        endDate=instant,
        type=HK_BODY_MASS,
        value=str(weight_kg),
        unit="kg",
    )


def map_distance(data_point: dict[str, Any]) -> RecordInput:
    """Distance accumulated over an Interval. Google reports millimeters.

    Live payload (calibrated 2026-08-07): the field is ``millimeters``
    (string), matching the discovery doc's ``Distance`` schema. The
    ``distanceMillimeters`` spelling only exists in ``MetricsSummary``
    (exercise summaries) — reading it here silently stored "0.0" for every
    native-path point.
    """
    block = data_point["distance"]
    start, end = _interval_bounds(block)
    distance_mm = float(block["millimeters"])
    return RecordInput(
        **_common_record_fields(data_point),
        startDate=start,
        endDate=end,
        type=HK_DISTANCE_WALKING_RUNNING,
        value=str(distance_mm / 1000.0),
        unit="m",
    )


def map_altitude(data_point: dict[str, Any]) -> RecordInput:
    """Elevation gained over an Interval. Google reports millimeters.

    Discovery doc's ``Altitude`` schema says ``gainMillimeters`` (string).
    Not yet live-verified — no altimeter device on the calibration account —
    but the discovery doc has matched every live-verified shape to date.
    """
    block = data_point["altitude"]
    start, end = _interval_bounds(block)
    altitude_mm = float(block["gainMillimeters"])
    return RecordInput(
        **_common_record_fields(data_point),
        startDate=start,
        endDate=end,
        type=HK_ALTITUDE_GAIN,
        value=str(altitude_mm / 1000.0),
        unit="m",
    )


def map_floors(data_point: dict[str, Any]) -> RecordInput:
    """Floors climbed over an Interval.

    Discovery doc's ``Floors`` schema says ``count`` (string). Not yet
    live-verified (no altimeter device on the calibration account).
    """
    block = data_point["floors"]
    start, end = _interval_bounds(block)
    return RecordInput(
        **_common_record_fields(data_point),
        startDate=start,
        endDate=end,
        type=HK_FLIGHTS_CLIMBED,
        value=str(block["count"]),
        unit="count",
    )


def map_active_zone_minutes(data_point: dict[str, Any]) -> RecordInput:
    """Active-zone minutes over an Interval.

    Live payload (calibrated 2026-08-06): the value field is
    ``activeZoneMinutes`` (string, same name as the block, matching the
    discovery doc), alongside a ``heartRateZone`` label. The guessed
    ``minutes`` field never appears — reading it silently stored "0" for
    every point.
    """
    block = data_point["activeZoneMinutes"]
    start, end = _interval_bounds(block)
    return RecordInput(
        **_common_record_fields(data_point),
        startDate=start,
        endDate=end,
        type=HK_ACTIVE_ZONE_MINUTES,
        value=str(block["activeZoneMinutes"]),
        unit="min",
    )


def map_daily_resting_heart_rate(data_point: dict[str, Any]) -> RecordInput:
    """One daily-aggregate resting heart rate.

    Live payload (calibrated 2026-08-06): civil ``date`` block only — the
    ``interval`` shape guessed from the discovery doc never appears.
    ``beatsPerMinute`` arrives as a string.
    """
    block = data_point["dailyRestingHeartRate"]
    start, end = _civil_day_bounds(block)
    return RecordInput(
        **_common_record_fields(data_point),
        startDate=start,
        endDate=end,
        type=HK_RESTING_HEART_RATE,
        value=str(block["beatsPerMinute"]),
        unit="count/min",
    )


def map_daily_oxygen_saturation(data_point: dict[str, Any]) -> RecordInput:
    """Daily-aggregate SpO2 average (percentage).

    Live payload (calibrated 2026-08-06): civil ``date`` block only, with
    ``averagePercentage`` / ``lowerBoundPercentage`` / ``upperBoundPercentage``.
    """
    block = data_point["dailyOxygenSaturation"]
    start, end = _civil_day_bounds(block)
    return RecordInput(
        **_common_record_fields(data_point),
        startDate=start,
        endDate=end,
        type=HK_OXYGEN_SATURATION,
        value=str(block["averagePercentage"]),
        unit="%",
    )


def map_body_fat(data_point: dict[str, Any]) -> RecordInput:
    """Body-fat percentage Sample (point in time)."""
    block = data_point["bodyFat"]
    instant = _sample_instant(block)
    return RecordInput(
        **_common_record_fields(data_point),
        startDate=instant,
        endDate=instant,
        type=HK_BODY_FAT_PERCENTAGE,
        value=str(block["percentage"]),
        unit="%",
    )


def map_height(data_point: dict[str, Any]) -> RecordInput:
    """Height Sample (point in time). Live payload reports millimeters."""
    block = data_point["height"]
    instant = _sample_instant(block)
    height_m = float(block["heightMillimeters"]) / 1000.0
    return RecordInput(
        **_common_record_fields(data_point),
        startDate=instant,
        endDate=instant,
        type=HK_HEIGHT,
        value=str(height_m),
        unit="m",
    )


def map_sleep_session(data_point: dict[str, Any]) -> list[RecordInput]:
    """Decompose a Google sleep session into one Record per stage interval.

    Live payload puts stage bounds flat on the stage object
    (``stages[].startTime`` / ``stages[].endTime``); the label is
    ``stages[].type``. Unknown labels are skipped (mapping coverage, not a
    payload error).
    """
    block = data_point["sleep"]
    common = _common_record_fields(data_point)
    records: list[RecordInput] = []
    for stage in block.get("stages") or []:
        start = _parse_dt(stage["startTime"])
        end = _parse_dt(stage["endTime"])
        mapped = _SLEEP_STAGE_MAP.get(str(stage["type"]).upper())
        if mapped is None:
            continue
        records.append(
            RecordInput(
                **common,
                startDate=start,
                endDate=end,
                type=SLEEP_TYPE,
                value=mapped,
            )
        )
    return records


def map_exercise(data_point: dict[str, Any]) -> WorkoutInput:
    block = data_point["exercise"]
    start, end = _interval_bounds(block)
    metrics = block.get("metricsSummary") or {}
    duration_seconds = (end - start).total_seconds()
    distance_mm = metrics.get("distanceMillimeters") or metrics.get(
        "distanceMillimiters"
    )
    distance_value: float | None = None
    if distance_mm is not None:
        distance_value = float(distance_mm) / 1_000_000.0  # mm → km

    extra_metadata: list[MetadataEntry] = []
    if "steps" in metrics:
        extra_metadata.append(MetadataEntry(key="steps", value=str(metrics["steps"])))
    if "averageHeartRateBeatsPerMinute" in metrics:
        extra_metadata.append(
            MetadataEntry(
                key="average_heart_rate_bpm",
                value=str(metrics["averageHeartRateBeatsPerMinute"]),
            )
        )

    return WorkoutInput(
        recordId=_record_id(data_point),
        startDate=start,
        endDate=end,
        creationDate=_creation_date(data_point),
        sourceName=SOURCE_NAME,
        durationUnit="s",
        duration=duration_seconds,
        workoutActivityType=str(block["exerciseType"]),
        caloriesBurned=float(metrics["caloriesKcal"])
        if "caloriesKcal" in metrics
        else None,
        caloriesUnit="kcal" if "caloriesKcal" in metrics else None,
        distance=distance_value,
        distanceUnit="km" if distance_value is not None else None,
        metadataEntry=extra_metadata or None,
    )


# Orchestrator ----------------------------------------------------------------


_RECORD_MAPPERS: dict[str, Callable[[dict[str, Any]], list[RecordInput]]] = {
    DATA_TYPE_STEPS: lambda dp: [map_steps(dp)],
    DATA_TYPE_ACTIVE_ENERGY_BURNED: lambda dp: [map_active_energy_burned(dp)],
    DATA_TYPE_HEART_RATE: lambda dp: [map_heart_rate(dp)],
    DATA_TYPE_WEIGHT: lambda dp: [map_weight(dp)],
    DATA_TYPE_SLEEP: map_sleep_session,
    DATA_TYPE_DISTANCE: lambda dp: [map_distance(dp)],
    DATA_TYPE_ALTITUDE: lambda dp: [map_altitude(dp)],
    DATA_TYPE_FLOORS: lambda dp: [map_floors(dp)],
    DATA_TYPE_ACTIVE_ZONE_MINUTES: lambda dp: [map_active_zone_minutes(dp)],
    DATA_TYPE_DAILY_RESTING_HEART_RATE: lambda dp: [map_daily_resting_heart_rate(dp)],
    DATA_TYPE_DAILY_OXYGEN_SATURATION: lambda dp: [map_daily_oxygen_saturation(dp)],
    DATA_TYPE_BODY_FAT: lambda dp: [map_body_fat(dp)],
    DATA_TYPE_HEIGHT: lambda dp: [map_height(dp)],
}

# Google rejects ``list`` for these — only rollUp / dailyRollUp / reconcile work.
# They're absent from DEFAULT_DATA_TYPES (so the default native-resolution sync
# skips them) but become available when the caller passes
# ``resolution_minutes=N`` to :func:`sync_user`.
ROLLUP_ONLY_DATA_TYPES: tuple[str, ...] = (DATA_TYPE_FLOORS,)

# Types that don't support the rollUp endpoint at all (Sessions, point-in-time
# Samples without an aggregation, pre-aggregated Daily summaries). When a
# resolution is requested, these fall back to the native ``list`` endpoint.
_ROLLUP_UNSUPPORTED_DATA_TYPES = frozenset(
    {
        DATA_TYPE_SLEEP,
        DATA_TYPE_EXERCISE,
        DATA_TYPE_HEIGHT,
        DATA_TYPE_DAILY_RESTING_HEART_RATE,
        DATA_TYPE_DAILY_OXYGEN_SATURATION,
    }
)


def _rollup_value(
    point: dict[str, Any], data_type: str
) -> tuple[str, str | None] | None:
    """Pull the aggregated value + unit from a rollupDataPoint for ``data_type``.

    Returns ``(value, unit)`` or ``None`` if the point has no value for this type.
    Field names are taken from the v4 discovery doc's ``*RollupValue`` schemas.
    """
    key = data_type.replace("-", "")  # rollup payload uses camelCase keys
    # Map kebab-case data type → camelCase block name in the response.
    block_key = {
        DATA_TYPE_STEPS: "steps",
        DATA_TYPE_DISTANCE: "distance",
        DATA_TYPE_HEART_RATE: "heartRate",
        DATA_TYPE_WEIGHT: "weight",
        DATA_TYPE_BODY_FAT: "bodyFat",
        DATA_TYPE_ALTITUDE: "altitude",
        DATA_TYPE_ACTIVE_ENERGY_BURNED: "activeEnergyBurned",
        DATA_TYPE_FLOORS: "floors",
        DATA_TYPE_ACTIVE_ZONE_MINUTES: "activeZoneMinutes",
    }.get(data_type, key)
    block = point.get(block_key)
    if not isinstance(block, dict):
        return None
    if data_type == DATA_TYPE_STEPS and "countSum" in block:
        return str(block["countSum"]), "count"
    if data_type == DATA_TYPE_FLOORS and "countSum" in block:
        return str(block["countSum"]), "count"
    if data_type == DATA_TYPE_DISTANCE and "millimetersSum" in block:
        return str(float(block["millimetersSum"]) / 1000.0), "m"
    if data_type == DATA_TYPE_ALTITUDE and "gainMillimetersSum" in block:
        return str(float(block["gainMillimetersSum"]) / 1000.0), "m"
    if data_type == DATA_TYPE_HEART_RATE and "beatsPerMinuteAvg" in block:
        return str(block["beatsPerMinuteAvg"]), "count/min"
    if data_type == DATA_TYPE_WEIGHT and "weightGramsAvg" in block:
        return str(float(block["weightGramsAvg"]) / 1000.0), "kg"
    if data_type == DATA_TYPE_BODY_FAT and "bodyFatPercentageAvg" in block:
        return str(block["bodyFatPercentageAvg"]), "%"
    if data_type == DATA_TYPE_ACTIVE_ENERGY_BURNED and "kcalSum" in block:
        return str(block["kcalSum"]), "kcal"
    if data_type == DATA_TYPE_ACTIVE_ZONE_MINUTES:
        # Sum across all heart-rate zones for a single "active zone minutes" value.
        total = 0
        for zone_key in (
            "sumInFatBurnHeartZone",
            "sumInCardioHeartZone",
            "sumInPeakHeartZone",
        ):
            if zone_key in block:
                total += int(block[zone_key])
        return str(total), "min"
    return None


# Map each rollup-capable data type to the same HK identifier its native
# (list-path) mapper uses, so downstream queries see one consistent type per
# metric.
_ROLLUP_RECORD_TYPES: dict[str, str] = {
    DATA_TYPE_STEPS: str(ActivityMetric.STEPS),
    DATA_TYPE_DISTANCE: HK_DISTANCE_WALKING_RUNNING,
    DATA_TYPE_HEART_RATE: HK_HEART_RATE,
    DATA_TYPE_WEIGHT: HK_BODY_MASS,
    DATA_TYPE_BODY_FAT: HK_BODY_FAT_PERCENTAGE,
    DATA_TYPE_ALTITUDE: HK_ALTITUDE_GAIN,
    DATA_TYPE_ACTIVE_ENERGY_BURNED: str(ActivityMetric.ACTIVE_CALORIES),
    DATA_TYPE_FLOORS: HK_FLIGHTS_CLIMBED,
    DATA_TYPE_ACTIVE_ZONE_MINUTES: HK_ACTIVE_ZONE_MINUTES,
}


def _rollup_to_record(data_type: str, point: dict[str, Any]) -> RecordInput | None:
    """Convert one ``rollupDataPoint`` to a :class:`RecordInput`."""
    valued = _rollup_value(point, data_type)
    if valued is None:
        return None
    value, unit = valued
    start = _parse_dt(point["startTime"])
    end = _parse_dt(point["endTime"])

    return RecordInput(
        recordId=None,
        startDate=start,
        endDate=end,
        creationDate=start,
        sourceName=SOURCE_NAME,
        type=_ROLLUP_RECORD_TYPES[data_type],
        value=value,
        unit=unit,
    )


def _daily_rollup_to_record(
    data_type: str, point: dict[str, Any]
) -> RecordInput | None:
    """Convert one civil-day ``rollupDataPoint`` (dailyRollUp) to a Record.

    dailyRollUp points carry ``civilStartTime`` / ``civilEndTime``
    (``{date: {...}, time: {}}``) instead of ``startTime`` / ``endTime``;
    value blocks are the same ``*RollupValue`` schemas as rollUp (verified
    live 2026-08-07). Civil dates are spanned as UTC days — the same
    convention as :func:`_civil_day_bounds` for the pre-aggregated daily-*
    types, since the payload carries no offset.
    """
    valued = _rollup_value(point, data_type)
    if valued is None:
        return None
    value, unit = valued
    start = _civil_day_bounds(point["civilStartTime"])[0]
    end = _civil_day_bounds(point["civilEndTime"])[0]

    return RecordInput(
        recordId=None,
        startDate=start,
        endDate=end,
        creationDate=start,
        sourceName=SOURCE_NAME,
        type=_ROLLUP_RECORD_TYPES[data_type],
        value=value,
        unit=unit,
    )


DEFAULT_DATA_TYPES: tuple[str, ...] = (
    DATA_TYPE_STEPS,
    DATA_TYPE_ACTIVE_ENERGY_BURNED,
    DATA_TYPE_HEART_RATE,
    DATA_TYPE_WEIGHT,
    DATA_TYPE_HEIGHT,
    DATA_TYPE_SLEEP,
    DATA_TYPE_EXERCISE,
    DATA_TYPE_DISTANCE,
    DATA_TYPE_ALTITUDE,
    DATA_TYPE_ACTIVE_ZONE_MINUTES,
    DATA_TYPE_DAILY_RESTING_HEART_RATE,
    DATA_TYPE_DAILY_OXYGEN_SATURATION,
    DATA_TYPE_BODY_FAT,
)

# Which of Google's three readonly scopes gates each data type we know about
# (including types this library doesn't map/ingest yet — a caller can still
# pass them via ``data_types``). Mirrors Google's own scope groupings, not
# something the API exposes for us to introspect.
_SCOPE_FOR_DATA_TYPE: dict[str, str] = {
    DATA_TYPE_STEPS: SCOPE_ACTIVITY_AND_FITNESS_READONLY,
    DATA_TYPE_ACTIVE_ENERGY_BURNED: SCOPE_ACTIVITY_AND_FITNESS_READONLY,
    DATA_TYPE_ACTIVE_MINUTES: SCOPE_ACTIVITY_AND_FITNESS_READONLY,
    DATA_TYPE_ACTIVE_ZONE_MINUTES: SCOPE_ACTIVITY_AND_FITNESS_READONLY,
    DATA_TYPE_ACTIVITY_LEVEL: SCOPE_ACTIVITY_AND_FITNESS_READONLY,
    DATA_TYPE_DISTANCE: SCOPE_ACTIVITY_AND_FITNESS_READONLY,
    DATA_TYPE_ALTITUDE: SCOPE_ACTIVITY_AND_FITNESS_READONLY,
    DATA_TYPE_FLOORS: SCOPE_ACTIVITY_AND_FITNESS_READONLY,
    DATA_TYPE_EXERCISE: SCOPE_ACTIVITY_AND_FITNESS_READONLY,
    DATA_TYPE_HEART_RATE: SCOPE_ACTIVITY_AND_FITNESS_READONLY,
    DATA_TYPE_HEART_RATE_VARIABILITY: SCOPE_ACTIVITY_AND_FITNESS_READONLY,
    DATA_TYPE_DAILY_RESTING_HEART_RATE: SCOPE_ACTIVITY_AND_FITNESS_READONLY,
    DATA_TYPE_SLEEP: SCOPE_SLEEP_READONLY,
    DATA_TYPE_WEIGHT: SCOPE_HEALTH_METRICS_AND_MEASUREMENTS_READONLY,
    DATA_TYPE_HEIGHT: SCOPE_HEALTH_METRICS_AND_MEASUREMENTS_READONLY,
    DATA_TYPE_BODY_FAT: SCOPE_HEALTH_METRICS_AND_MEASUREMENTS_READONLY,
    DATA_TYPE_OXYGEN_SATURATION: SCOPE_HEALTH_METRICS_AND_MEASUREMENTS_READONLY,
    DATA_TYPE_DAILY_OXYGEN_SATURATION: SCOPE_HEALTH_METRICS_AND_MEASUREMENTS_READONLY,
}


def scope_filtered_data_types(
    connection: GoogleHealthConnection, data_types: list[str] | None = None
) -> list[str]:
    """Resolve the requested data types down to what ``connection.scopes`` allows.

    ``data_types=None`` means "the package default set", so it's expanded here
    (mirroring :func:`sync_user`'s own default-plus-rollup-only expansion)
    before filtering — otherwise every caller of this helper would have to
    know that detail. A data type absent from :data:`_SCOPE_FOR_DATA_TYPE` is
    passed through unfiltered rather than dropped, so a future data type
    added to the package without a mapping update here fails open (reactive
    403 handling in :func:`sync_user` still applies) instead of silently
    never syncing.

    Intended as defense-in-depth alongside that reactive 403 handling: a
    connection's ``scopes`` bookkeeping is set once at OAuth time and is the
    only local signal callers have of what the live token can actually
    return, so this skips a request entirely when it says the scope isn't
    there instead of relying solely on Google's API to say no.
    """
    if data_types is None:
        requested = list(DEFAULT_DATA_TYPES) + [
            dt for dt in ROLLUP_ONLY_DATA_TYPES if dt not in DEFAULT_DATA_TYPES
        ]
    else:
        requested = list(data_types)
    granted = set(connection.scopes or [])
    if not granted:
        # An empty list is bookkeeping we can't trust, not proof of zero
        # grants: Google's token response may legally omit ``scope`` (RFC
        # 6749 §5.1) when the grant matches what was requested, which
        # persists [] here even for a fully-granted connection. Fail open —
        # keep relying on sync_user's reactive 403 handling — rather than
        # going permanently and silently dark on a field that can be blank
        # for reasons unrelated to what the user actually granted.
        return requested
    allowed = [
        dt
        for dt in requested
        if dt not in _SCOPE_FOR_DATA_TYPE or _SCOPE_FOR_DATA_TYPE[dt] in granted
    ]
    skipped = [dt for dt in requested if dt not in allowed]
    if skipped:
        logger.info(
            "googlehealth sync: skipping %s for connection %s — required "
            "scope not granted",
            skipped,
            connection.pk,
        )
    return allowed


def _civil(ts: datetime) -> str:
    """Format ``ts`` as the civil-time string Google's filter language expects.

    No timezone, no microseconds — matches the codelab pattern
    ``"2026-02-22T00:00:00"``.
    """
    return (
        ts.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    )


# Server-side filter support per data-type family, verified empirically
# against the live API on 2026-07-30 by probing candidate member names
# (rejections return INVALID_DATA_POINT_FILTER_DATA_TYPE_MEMBER, so probing
# is cheap and unambiguous):
#   * Sample types filter on ``<key>.sample_time.civil_time``. The earlier
#     2026-05-15 conclusion that samples were unfilterable only tried
#     interval-style members — the ``sampleTime`` payload field was never
#     attempted. Without this filter a sample fetch walks the account's
#     ENTIRE history (observed: a heart-rate sync that never finished).
#   * Daily aggregates filter on ``<key>.date`` (date-only literal).
#   * Sleep (Session) rejects every member tried (``sample_time.*``,
#     ``session.civil_start_time``, ``date``, ``civil_time``, ``interval.*``)
#     — fetched unfiltered; pagination + recency ordering bound the result.
_SAMPLE_TIME_FILTER_DATA_TYPES = frozenset(
    {
        DATA_TYPE_HEART_RATE,
        DATA_TYPE_WEIGHT,
        DATA_TYPE_BODY_FAT,
        DATA_TYPE_HEIGHT,
    }
)
_DATE_FILTER_DATA_TYPES = frozenset(
    {
        DATA_TYPE_DAILY_RESTING_HEART_RATE,
        DATA_TYPE_DAILY_OXYGEN_SATURATION,
    }
)
_UNFILTERABLE_DATA_TYPES = frozenset({DATA_TYPE_SLEEP})


def _build_filter(data_type: str, start: datetime, end: datetime) -> str | None:
    """Return the ``filter`` query-string value for a given data type, or ``None``
    to fetch unfiltered.

    One-sided lower bound only: Google's filter language rejects
    ``civil_end_time``/``end_time`` as filterable fields (verified against
    ``steps``), so the upper bound is enforced client-side via
    :func:`_window_records` before ingest. Member names per data-type family
    are verified empirically — see the frozensets above. Only Sleep remains
    unfilterable.
    """
    if data_type in _UNFILTERABLE_DATA_TYPES:
        return None
    key = data_type.replace("-", "_")
    if data_type in _SAMPLE_TIME_FILTER_DATA_TYPES:
        return f'{key}.sample_time.civil_time >= "{_civil(start)}"'
    if data_type in _DATE_FILTER_DATA_TYPES:
        return f'{key}.date >= "{start.date().isoformat()}"'
    return f'{key}.interval.civil_start_time >= "{_civil(start)}"'


# Basal calories --------------------------------------------------------------


_BASAL_RESULT_KEY = "basal-calories"

# Queried rollup-only as an input to compute_basal_calories; deliberately not a
# public DATA_TYPE_* — totals include basal burn and are never ingested (storing
# them under an ACTIVE identifier was the pre-0.9.0 stopgap this replaced).
_TOTAL_CALORIES = "total-calories"


def compute_basal_calories(
    connection: GoogleHealthConnection,
    *,
    start: datetime,
    end: datetime,
    client: GoogleHealthClient | None = None,
    admin_create_date: datetime | None = None,
) -> int:
    """Derive daily ``BASAL_CALORIES`` as total-calories − active-energy-burned.

    Google keeps its own energy ledger: ``total-calories`` (everything burned)
    minus ``active-energy-burned`` (the basal-excluded series this library
    ingests as ACTIVE) leaves the day's non-active burn — real per-user data,
    measured by the same device that produced the other series.

    This replaced the pre-0.9.0 profile-based Mifflin/median estimate: the
    live profile payload carries ``age`` only (no gender, DOB, or height —
    issue #29), so that path always emitted a flat 2000 kcal default. For
    profile-supplied BMR math, use ``healthdatamodel.bmr`` directly.

    Google does define a true BMR series (``basal-energy-burned``, mapped
    from Fitbit's ``caloriesBMR`` per the official migration table), but as
    of 2026-08-07 it supports only ``list``/``reconcile`` (no rollups) and
    returns zero points for Fitbit accounts. If it ever populates, prefer it
    over this derivation.

    Days are 86400s rollup windows anchored at ``start``'s UTC midnight. A day
    with no total-calories window is skipped, not defaulted (device not yet
    synced); a missing active window counts as 0 (a fully sedentary day).
    """
    owns_client = client is None
    if client is None:
        client = GoogleHealthClient(connection)

    window_start = datetime.combine(
        start.date(), datetime.min.time(), tzinfo=timezone.utc
    )
    window_end = datetime.combine(
        end.date() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc
    )

    def _daily_kcal(
        data_type: str, block_key: str
    ) -> dict[datetime, tuple[float, datetime]]:
        days: dict[datetime, tuple[float, datetime]] = {}
        for point in client.iter_roll_up(
            data_type, start=window_start, end=window_end, window_seconds=86400
        ):
            block = point.get(block_key)
            if not isinstance(block, dict) or "kcalSum" not in block:
                continue
            p_start = _parse_dt(point["startTime"])
            days[p_start] = (float(block["kcalSum"]), _parse_dt(point["endTime"]))
        return days

    try:
        totals = _daily_kcal(_TOTAL_CALORIES, "totalCalories")
        actives = _daily_kcal(DATA_TYPE_ACTIVE_ENERGY_BURNED, "activeEnergyBurned")
    finally:
        if owns_client:
            client.close()

    creation = admin_create_date or datetime.now(timezone.utc)
    records: list[RecordInput] = []
    for day_start in sorted(totals):
        total, day_end = totals[day_start]
        active = actives.get(day_start, (0.0, day_end))[0]
        records.append(
            RecordInput(
                recordId=f"basal-{day_start.date().isoformat()}",
                startDate=day_start,
                endDate=day_end,
                creationDate=creation,
                sourceName=SOURCE_NAME,
                type=str(ActivityMetric.BASAL_CALORIES),
                value=f"{max(total - active, 0.0):.3f}",
                unit="kcal",
            )
        )

    ingest_records(connection.customer, records, source=DataSource.GOOGLE_HEALTH)
    return len(records)


def _sync_one_data_type(
    connection: GoogleHealthConnection,
    client: GoogleHealthClient,
    data_type: str,
    *,
    start: datetime,
    end: datetime,
    resolution_minutes: int | None,
    result: SyncResult,
) -> list[RecordInput]:
    """Fetch, map and ingest a single data type.

    Updates ``result.counts`` and returns the mapped records that were
    ingested, so the caller decides what to retain. Workouts return ``[]``
    (downstream stats don't consume them).
    """
    use_rollup = (
        resolution_minutes is not None
        and data_type not in _ROLLUP_UNSUPPORTED_DATA_TYPES
    )

    if use_rollup:
        if resolution_minutes == 1440:
            # Daily resolution routes through dailyRollUp: aggregation aligned
            # to the user's civil days (Google resolves the timezone), not to
            # 86400s windows anchored at whatever timestamp `start` happens
            # to be.
            rollup_points = client.iter_daily_roll_up(
                data_type, start_date=start.date(), end_date=end.date()
            )
            converter = _daily_rollup_to_record
        else:
            rollup_points = client.iter_roll_up(
                data_type,
                start=start,
                end=end,
                window_seconds=resolution_minutes * 60,
            )
            converter = _rollup_to_record
        records = [
            rec
            for rec in (converter(data_type, p) for p in rollup_points)
            if rec is not None
        ]
        ingest_records(connection.customer, records, source=DataSource.GOOGLE_HEALTH)
        result.counts[data_type] = len(records)
        return records

    filter_expr = _build_filter(data_type, start, end)
    data_points = list(client.iter_data_points(data_type, filter=filter_expr))

    if data_type == DATA_TYPE_EXERCISE:
        workouts = _window_records([map_exercise(dp) for dp in data_points], start, end)
        ingest_workouts(connection.customer, workouts, source=DataSource.GOOGLE_HEALTH)
        result.counts[data_type] = len(workouts)
        return []

    mapper = _RECORD_MAPPERS.get(data_type)
    if mapper is None:
        return []
    records: list[RecordInput] = []
    skipped = 0
    for dp in data_points:
        try:
            records.extend(mapper(dp))
        except Exception as exc:  # noqa: BLE001 - one bad point must not abort the type
            skipped += 1
            logger.warning(
                "googlehealth sync: skipping unmappable %s point for connection %s: %s: %s",
                data_type,
                connection.pk,
                type(exc).__name__,
                exc,
            )
    if skipped:
        logger.warning(
            "googlehealth sync: %s: skipped %d unmappable point(s) for connection %s",
            data_type,
            skipped,
            connection.pk,
        )
    records = _window_records(records, start, end)
    ingest_records(connection.customer, records, source=DataSource.GOOGLE_HEALTH)
    result.counts[data_type] = len(records)
    return records


def _window_records(records: list[Any], start: datetime, end: datetime) -> list[Any]:
    """Return only the records (or workouts) overlapping [start, end].

    This is the client-side upper bound the server can't provide:
    ``_build_filter`` emits a one-sided lower bound (Google rejects
    ``civil_end_time``/``end_time`` as filterable fields) and Sleep has no
    server-side filter at all, so an unclamped native fetch ingests
    everything from ``start`` to the present — or, for Sleep, the account's
    entire history. Applied before ingest in :func:`_sync_one_data_type` and
    again when bounding ``SyncResult.records``. Rollup types are already
    window-bounded server-side, so it's a cheap no-op filter for them.
    """
    return [rec for rec in records if rec.endDate >= start and rec.startDate <= end]


def sync_user(
    connection: GoogleHealthConnection,
    *,
    start: datetime,
    end: datetime,
    data_types: list[str] | None = None,
    resolution_minutes: int | None = None,
    client: GoogleHealthClient | None = None,
    compute_basal: bool = True,
    collect_records: bool = False,
) -> SyncResult:
    """Fetch + ingest all configured data types for ``connection`` over [start, end].

    Pass a pre-built ``client`` to override the default (useful in tests).
    With ``compute_basal=True`` (default), runs :func:`compute_basal_calories`
    after the main ingest so a daily ``BASAL_CALORIES`` series is available
    for downstream MET calculations.

    Active energy comes straight from Google's ``active-energy-burned`` series
    (in :data:`DEFAULT_DATA_TYPES`), which is already basal-excluded per
    Apple/HealthKit ActiveEnergyBurned semantics. Earlier releases (< 0.9.0)
    reconstructed it as ``total-calories`` rollups minus a caller-supplied
    ``basal_rate``; that parameter — and total-calories ingestion entirely —
    were removed once Google shipped the real series (live 2026-08-07), since
    a week of side-by-side daily rollups showed the reconstruction
    overestimating active energy by ~430–800 kcal/day.

    Failure isolation: one data type failing (bad filter, schema drift, a
    transient error on one endpoint) does not abort the others — the failure
    is recorded in ``SyncResult.errors`` and the sync continues. Credential
    problems (:class:`OAuthError`) still abort the whole sync, since they
    would fail every subsequent request anyway; likewise an
    ``ACCOUNT_NOT_LINKED`` API error stops the sweep and marks the connection
    :attr:`~googlehealth.models.ConnectionStatus.UNLINKED` (the account has no
    Google Health profile — permanent until the user reconnects with the right
    one). ``compute_basal_calories`` is likewise treated as an enrichment: its
    failure is recorded, not raised.

    ``collect_records=True`` additionally returns the mapped Records on
    ``SyncResult.records``, so callers can compute derived stats from the
    in-memory payload instead of reading the Record table back (the table is
    write-mostly by design; DB recompute is the backup path). Workouts are
    not collected.

    ``resolution_minutes`` switches the ingest path:

    * ``None`` (default) — native granularity via the ``list`` endpoint. Each
      Google data point becomes one Record. Sleep stages decompose into
      per-stage records; exercise → Workout.

    * positive int — aggregate via the ``rollUp`` endpoint with
      ``windowSize={N*60}s``. Each rollup window becomes one Record. Data
      types that don't support rollUp (sleep, exercise, height, daily-*)
      use the native path instead.

    * ``1440`` exactly — aggregate via ``dailyRollUp``: one record per
      **civil day** in the user's timezone (Google resolves it), rather
      than 86400s windows anchored to ``start``.

    With a resolution set, ``floors`` becomes usable (the ``list`` endpoint
    rejects it; ``rollUp`` is its only option).
    """
    if resolution_minutes is not None and resolution_minutes <= 0:
        raise ValueError("resolution_minutes must be positive or None")

    result = SyncResult()
    owns_client = client is None
    if client is None:
        client = GoogleHealthClient(connection)

    requested = list(data_types or DEFAULT_DATA_TYPES)
    # Expand the default set with rollup-only types when a resolution is set.
    if resolution_minutes is not None and data_types is None:
        for dt in ROLLUP_ONLY_DATA_TYPES:
            if dt not in requested:
                requested.append(dt)

    try:
        for data_type in requested:
            try:
                type_records = _sync_one_data_type(
                    connection,
                    client,
                    data_type,
                    start=start,
                    end=end,
                    resolution_minutes=resolution_minutes,
                    result=result,
                )
                if collect_records:
                    result.records.extend(_window_records(type_records, start, end))
            except OAuthError:
                # A credential problem fails every subsequent request too —
                # no point grinding through the remaining types.
                raise
            except GoogleHealthAPIError as exc:
                result.errors[data_type] = f"{type(exc).__name__}: {exc}"
                if exc.reason == ERROR_REASON_ACCOUNT_NOT_LINKED:
                    # The Google account has no Fitbit profile: every remaining
                    # type (and basal) would fail identically. Mark the
                    # connection so consumers can surface "reconnect with the
                    # right account", and stop here.
                    connection.status = ConnectionStatus.UNLINKED
                    connection.save(update_fields=["status"])
                    logger.warning(
                        "googlehealth sync: connection %s is not linked to "
                        "Google Health — marked unlinked, aborting sync",
                        connection.pk,
                    )
                    break
                logger.warning(
                    "googlehealth sync: %s failed for connection %s: %s: %s",
                    data_type,
                    connection.pk,
                    type(exc).__name__,
                    exc,
                )
            except Exception as exc:  # noqa: BLE001 - isolate per-type failures
                logger.warning(
                    "googlehealth sync: %s failed for connection %s: %s: %s",
                    data_type,
                    connection.pk,
                    type(exc).__name__,
                    exc,
                )
                result.errors[data_type] = f"{type(exc).__name__}: {exc}"

        if compute_basal and connection.status != ConnectionStatus.UNLINKED:
            # An enrichment, not a prerequisite: a failure here must not
            # discard an otherwise-complete sync.
            try:
                basal_count = compute_basal_calories(
                    connection, start=start, end=end, client=client
                )
                result.counts[_BASAL_RESULT_KEY] = basal_count
            except OAuthError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "googlehealth sync: compute_basal_calories failed for "
                    "connection %s: %s: %s — continuing without basal",
                    connection.pk,
                    type(exc).__name__,
                    exc,
                )
                result.errors[_BASAL_RESULT_KEY] = f"{type(exc).__name__}: {exc}"
    finally:
        if owns_client:
            client.close()

    connection.last_sync_at = datetime.now(timezone.utc)
    connection.save(update_fields=["last_sync_at"])
    result.finished_at = datetime.now(timezone.utc)
    return result
