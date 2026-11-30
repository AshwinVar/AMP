"""Unit tests for analytics_engine — the pure compute core.

These functions turn raw ORM rows into the OEE / KPI / alert numbers that every
dashboard, report, agent and read-model depends on. They are pure (plain args in,
dicts/lists out), so a regression in the math is both easy to introduce and
invisible until a customer sees a wrong number. This locks the arithmetic down
with lightweight stub rows (SimpleNamespace) — no DB needed.

Run:  python backend/test_analytics_engine.py     (exit 0 = pass)
"""

import sys

# PRINTING THE CURRENCY SYMBOL MUST NOT KILL A PASSING SUITE.
#
# A Windows console is cp1252 by default, and '\u20b9' has no cp1252 code point.
# Before this line, the suite ran green and then died with UnicodeEncodeError on
# the print that announced it -- a non-zero exit from a test that had passed.
# CI's runners are UTF-8, so CI never saw it; only a developer did.
# test_currency_single.py pins this for every suite carrying the symbol.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
from types import SimpleNamespace

import analytics_engine as ae


def _rec(**kw):
    kw.setdefault("machine", None)
    return SimpleNamespace(**kw)


def test_parse_duration_to_minutes():
    assert ae.parse_duration_to_minutes("2h 30m") == 150
    assert ae.parse_duration_to_minutes("1h30m") == 90
    assert ae.parse_duration_to_minutes("45m") == 45
    assert ae.parse_duration_to_minutes("3h") == 180
    assert ae.parse_duration_to_minutes("90") == 90          # bare number = minutes
    assert ae.parse_duration_to_minutes("") == 0
    assert ae.parse_duration_to_minutes(None) == 0
    print("PASS parse_duration_to_minutes handles h/m/bare/empty")


def test_calculate_oee_known_values():
    # availability 400/480=.8333, performance (30*700)/(400*60)=.875,
    # quality 690/700=.9857 -> oee .71875 -> 72.
    oee = ae.calculate_oee_from_record(_rec(
        runtime_minutes=400, planned_minutes=480,
        ideal_cycle_time_seconds=30, total_count=700, good_count=690,
    ))
    assert oee == {"availability": 83, "performance": 88, "quality": 99, "oee": 72}, oee
    print("PASS calculate_oee_from_record computes the OEE components")


def test_calculate_oee_zero_guards_and_perf_cap():
    # Every divisor is guarded — no ZeroDivisionError, components fall to 0.
    z = ae.calculate_oee_from_record(_rec(
        runtime_minutes=0, planned_minutes=0,
        ideal_cycle_time_seconds=0, total_count=0, good_count=0,
    ))
    assert z == {"availability": 0, "performance": 0, "quality": 0, "oee": 0}, z
    # Performance is capped at 100% even when the ideal cycle time implies >1.
    fast = ae.calculate_oee_from_record(_rec(
        runtime_minutes=100, planned_minutes=100,
        ideal_cycle_time_seconds=600, total_count=100, good_count=100,
    ))
    assert fast["performance"] == 100 and fast["oee"] == 100, fast
    print("PASS calculate_oee_from_record guards divide-by-zero + caps performance")


def test_calculate_oee_caps_availability_and_quality():
    # A machine that ran PAST its planned minutes (runtime 500 > planned 480)
    # must not report availability above 100% — availability 500/480 = 1.0417
    # clamps to 1.0 -> 100 (was 104). performance (30*700)/(500*60) = .70 -> 70;
    # quality 690/700 = .9857 -> 99; oee = 1.0 * .70 * .9857 = .69 -> 69.
    over_run = ae.calculate_oee_from_record(_rec(
        runtime_minutes=500, planned_minutes=480,
        ideal_cycle_time_seconds=30, total_count=700, good_count=690,
    ))
    assert over_run["availability"] == 100, over_run
    assert over_run["oee"] == 69, over_run
    # good_count 110 > total_count 100 (a data-entry slip): quality 1.10 clamps
    # to 1.0 -> 100 (was 110). availability 100/100 = 1.0 -> 100; performance
    # (30*100)/(100*60) = .50 -> 50; oee = 1.0 * .50 * 1.0 = .50 -> 50.
    over_good = ae.calculate_oee_from_record(_rec(
        runtime_minutes=100, planned_minutes=100,
        ideal_cycle_time_seconds=30, total_count=100, good_count=110,
    ))
    assert over_good["quality"] == 100, over_good
    assert over_good["oee"] == 50, over_good
    print("PASS calculate_oee_from_record caps availability + quality at 100%")


def test_build_shift_kpis():
    rows = ae.build_shift_kpis([
        SimpleNamespace(shift_name="A", target_output=100, actual_output=90),
        SimpleNamespace(shift_name="B", target_output=0, actual_output=0),
    ])
    assert rows[0] == {"shift_name": "A", "target_output": 100, "actual_output": 90,
                       "efficiency": 90, "gap": 10}, rows[0]
    # zero target -> no efficiency (None): not a crash, and not a 0% for a shift
    # nobody planned (test_no_target_no_shift_efficiency.py)
    assert rows[1]["efficiency"] is None, rows[1]
    print("PASS build_shift_kpis computes efficiency + gap (zero target has none)")


def test_build_shift_kpis_null_outputs_are_safe_and_honest():
    # A raw-SQL/legacy row can hold NULL in target_output/actual_output (Integer
    # nullable=False, no default — not retro-applied to old rows). Before the
    # coalesce this 500-ed the whole /analytics/shift-kpis + executive-oee reads
    # (`None / int`, `int - None`). A NULL output means "nothing recorded" -> 0.
    rows = ae.build_shift_kpis([
        SimpleNamespace(shift_name="null-actual", target_output=100, actual_output=None),
        SimpleNamespace(shift_name="null-target", target_output=None, actual_output=40),
        SimpleNamespace(shift_name="both-null", target_output=None, actual_output=None),
    ])
    # NULL actual with a real target: 0/100 -> 0% efficiency, gap = full target.
    assert rows[0] == {"shift_name": "null-actual", "target_output": 100,
                       "actual_output": 0, "efficiency": 0, "gap": 100}, rows[0]
    # NULL target: never a crash, and no efficiency (None) rather than a 0% for
    # a shift with nothing to measure against (test_no_target_no_shift_efficiency.py);
    # gap = 0 - 40 = -40.
    assert rows[1] == {"shift_name": "null-target", "target_output": 0,
                       "actual_output": 40, "efficiency": None, "gap": -40}, rows[1]
    assert rows[2] == {"shift_name": "both-null", "target_output": 0,
                       "actual_output": 0, "efficiency": None, "gap": 0}, rows[2]
    print("PASS build_shift_kpis coalesces NULL outputs to 0 (no 500, honest gap)")


def test_management_summary_null_shift_outputs_reconcile_with_sql_sums():
    # The hydrated-row path (summing shifts in Python) must produce the SAME
    # attainment as the SQL path (shift_sums from COALESCE(SUM(..),0)). SQL SUM
    # skips NULL rows, so a NULL output contributes 0 there; the Python path must
    # match. Targets 100 + NULL + 50 -> 150; actuals 80 + 30 + NULL -> 110;
    # attainment = 110/150 = 73.33 -> 73. A NULL row must not crash or shift the
    # denominator away from the SQL basis (rule-3).
    shifts = [
        SimpleNamespace(target_output=100, actual_output=80),
        SimpleNamespace(target_output=None, actual_output=30),
        SimpleNamespace(target_output=50, actual_output=None),
    ]
    s = ae.build_management_summary([], [], shifts, [])
    assert s["target_output"] == 150, s["target_output"]
    assert s["actual_output"] == 110, s["actual_output"]
    assert s["target_achievement"] == 73, s["target_achievement"]
    # The SQL path (shift_sums pre-aggregated, NULL rows already dropped by SUM)
    # yields the identical headline — this is the byte-for-byte reconciliation.
    s_sql = ae.build_management_summary([], [], [], [], shift_sums=(150, 110))
    assert s_sql["target_achievement"] == s["target_achievement"]
    assert (s_sql["target_output"], s_sql["actual_output"]) == (
        s["target_output"], s["actual_output"])
    print("PASS build_management_summary reconciles NULL-shift list path with SQL sums")


def test_build_oee_trends_indexes_and_names_machines():
    r1 = _rec(machine_id=1, machine=SimpleNamespace(name="CNC-1"),
              runtime_minutes=400, planned_minutes=480, ideal_cycle_time_seconds=30,
              total_count=700, good_count=690, rejected_count=10)
    r2 = _rec(machine_id=2, machine=None,
              runtime_minutes=100, planned_minutes=100, ideal_cycle_time_seconds=30,
              total_count=100, good_count=100, rejected_count=0)
    rows = ae.build_oee_trends([r1, r2])
    assert rows[0]["record"] == 1 and rows[0]["machine_name"] == "CNC-1"
    assert rows[1]["record"] == 2 and rows[1]["machine_name"] == "Machine 2"  # fallback name
    assert rows[0]["oee"] == 72
    print("PASS build_oee_trends indexes records and falls back on missing machine name")


def test_build_oee_trends_coalesces_null_counts_to_reconcile_with_oee():
    # A legacy / raw-SQL / migration row can hold NULL in the nullable=False
    # total/good/rejected columns (the constraint is not retro-applied). The OEE
    # calculate_oee_from_record returns ALREADY reads those as 0, but the raw counts
    # used to be passed through untouched — so /analytics/oee-trends emitted a row
    # whose oee was 0 while good/total came back `null`: the row disagreed with its
    # own OEE (rule-3) and leaked a null the trend chart's numeric payload must
    # re-handle (the exact null the sibling GET /production-records heals to 0 via
    # ProductionResponse). Coalesced, the counts read 0 and reconcile with the OEE.

    # All counts NULL: oee is 0 (no measured production) AND the counts are 0, not null.
    allnull = _rec(machine_id=7, machine=SimpleNamespace(name="CNC-7"),
                   runtime_minutes=None, planned_minutes=None,
                   ideal_cycle_time_seconds=None, total_count=None,
                   good_count=None, rejected_count=None)
    # One NULL count beside real minutes: total/good NULL -> quality 0 -> oee 0,
    # and the counts come back 0 rather than null.
    partial = _rec(machine_id=8, machine=SimpleNamespace(name="CNC-8"),
                   runtime_minutes=400, planned_minutes=480,
                   ideal_cycle_time_seconds=30, total_count=None,
                   good_count=None, rejected_count=None)
    rows = ae.build_oee_trends([allnull, partial])

    for row in rows:
        for field in ("good_count", "rejected_count", "total_count"):
            assert row[field] == 0, (row["machine_name"], field, row[field])
            assert isinstance(row[field], int) and row[field] is not None, (field, row[field])
        # the row reconciles with its own OEE: no counts -> no production -> oee 0.
        assert row["oee"] == 0, row

    # A real recorded 0 count is preserved (not confused with a healed NULL), and a
    # real non-zero count is passed through unchanged.
    real = _rec(machine_id=9, machine=SimpleNamespace(name="CNC-9"),
                runtime_minutes=400, planned_minutes=480, ideal_cycle_time_seconds=30,
                total_count=700, good_count=700, rejected_count=0)
    real_row = ae.build_oee_trends([real])[0]
    assert real_row["total_count"] == 700 and real_row["good_count"] == 700
    assert real_row["rejected_count"] == 0
    print("PASS build_oee_trends coalesces NULL counts to 0 (reconciles with OEE, no leaked null)")


def test_normalize_downtime_reason():
    # A NULL / empty / whitespace-only reason coalesces to "Unknown" (matching the
    # canonical read-model ai.downtime._norm_reason); a real reason is untouched.
    assert ae.normalize_downtime_reason(None) == "Unknown"
    assert ae.normalize_downtime_reason("") == "Unknown"
    assert ae.normalize_downtime_reason("   ") == "Unknown"
    assert ae.normalize_downtime_reason("Tool Change") == "Tool Change"
    assert ae.normalize_downtime_reason("  Breakdown  ") == "Breakdown"   # trimmed
    print("PASS normalize_downtime_reason coalesces null/empty to 'Unknown'")


def test_management_summary_null_reason_labels_unknown_not_null():
    # A legacy / raw-SQL DowntimeLog can hold a NULL reason (Column nullable=False,
    # but that isn't retro-applied to old rows) or an empty string. Used raw as the
    # top-loss-reason label, a NULL surfaced as a literal `None`/`null` in the
    # payload. It must coalesce to "Unknown" — and, when it carries the most
    # minutes, be NAMED as the top reason (not silently dropped).
    machines = [SimpleNamespace(id=1, name="CNC-1", status="Running")]
    downtime = [
        SimpleNamespace(machine_id=1, reason=None, duration="2h"),        # 120 min
        SimpleNamespace(machine_id=1, reason="Tool Change", duration="30m"),  # 30 min
    ]
    s = ae.build_management_summary(machines, downtime, [], [])
    assert s["total_downtime_minutes"] == 150, s["total_downtime_minutes"]
    # 120 (Unknown) > 30 (Tool Change): the coalesced label is the top loss reason.
    assert s["top_loss_reason"] == "Unknown", s["top_loss_reason"]
    assert s["top_loss_reason"] is not None                                # never a null label
    print("PASS build_management_summary labels a NULL downtime reason 'Unknown', not null")


def test_management_summary_null_and_empty_reason_merge_into_one_bucket():
    # A NULL reason and an empty-string reason are the SAME unlabelled stop — they
    # must fold into a single "Unknown" bucket (parts sum to the whole, rule-3),
    # exactly as the read-model / the costing "Unassigned" merge already do.
    downtime = [
        SimpleNamespace(machine_id=1, reason=None, duration="1h"),   # 60 min
        SimpleNamespace(machine_id=1, reason="", duration="30m"),    # 30 min
    ]
    s = ae.build_management_summary(
        [SimpleNamespace(id=1, name="M", status="Running")], downtime, [], [])
    # Both fold to "Unknown": 60 + 30 = 90 total, one reason bucket carrying it all.
    assert s["total_downtime_minutes"] == 90, s["total_downtime_minutes"]
    assert s["top_loss_reason"] == "Unknown", s["top_loss_reason"]
    print("PASS build_management_summary merges NULL and empty reason into one 'Unknown' bucket")


def test_build_management_summary():
    machines = [SimpleNamespace(id=1, name="CNC-1", status="Breakdown"),
                SimpleNamespace(id=2, name="CNC-2", status="Running")]
    downtime = [SimpleNamespace(machine_id=1, reason="Tool Change", duration="1h"),
                SimpleNamespace(machine_id=1, reason="Breakdown", duration="90m"),
                SimpleNamespace(machine_id=2, reason="Tool Change", duration="30m")]
    shifts = [SimpleNamespace(target_output=100, actual_output=80)]
    recs = [_rec(runtime_minutes=400, planned_minutes=480, ideal_cycle_time_seconds=30,
                 total_count=700, good_count=690)]
    s = ae.build_management_summary(machines, downtime, shifts, recs)
    assert s["total_downtime_minutes"] == 180                     # 60 + 90 + 30
    assert s["estimated_loss_value"] is None                      # no unit value -> no ₹ (ADR-0010)
    assert s["top_loss_reason"] == "Tool Change"                 # 60+30=90 > 90 breakdown? tie -> first max
    assert s["worst_machine"] == "CNC-1" and s["worst_machine_downtime"] == 150
    assert s["breakdown_count"] == 1 and s["machine_count"] == 2
    assert s["target_achievement"] == 80 and s["avg_oee"] == 72
    print("PASS build_management_summary rolls up downtime, loss, worst machine, OEE")


def test_management_summary_uses_pooled_not_averaged_oee():
    # A tiny perfect run + a large poor run. Averaging per-record OEE would give
    # (100 + 20) / 2 = 60; pooling (ratio of sums) weights by volume and gives 21.
    # This pins the standardised pooled aggregation.
    recs = [
        _rec(planned_minutes=10, runtime_minutes=10, ideal_cycle_time_seconds=60,
             total_count=10, good_count=10),
        _rec(planned_minutes=1000, runtime_minutes=500, ideal_cycle_time_seconds=30,
             total_count=500, good_count=400),
    ]
    s = ae.build_management_summary([], [], [], recs)
    assert s["avg_oee"] == ae.pooled_oee(recs)["oee"], s["avg_oee"]
    assert s["avg_oee"] == 21 and s["avg_oee"] != 60, s["avg_oee"]
    print("PASS build_management_summary pools OEE (volume-weighted), not averages")


def test_estimated_loss_value_uses_unit_rate_when_given():
    machines = [SimpleNamespace(id=1, name="M1", status="Running")]
    downtime = [SimpleNamespace(machine_id=1, reason="Breakdown", duration="2 hrs")]  # 120 min
    shifts = [SimpleNamespace(target_output=100, actual_output=90)]
    recs = [_rec(runtime_minutes=400, planned_minutes=480, ideal_cycle_time_seconds=30,
                 total_count=700, good_count=690)]
    # run-rate = 690 good / 400 min = 1.725 units/min; 120 min downtime -> 207 lost units.
    no_rate = ae.build_management_summary(machines, downtime, shifts, recs)
    assert no_rate["estimated_loss_units"] == 207
    assert no_rate["estimated_loss_value"] is None          # no rate -> no ₹ (was a fabricated 120*8)
    assert no_rate["unit_value_gbp"] is None

    priced = ae.build_management_summary(machines, downtime, shifts, recs, unit_value_gbp=4.50)
    assert priced["estimated_loss_units"] == 207
    assert priced["estimated_loss_value"] == 932             # 207 lost units x ₹4.50 = 931.5, half up
    assert priced["unit_value_gbp"] == 4.50

    # A configured rate of 0 is a real ₹0 margin -> ₹0, NOT the ₹8/min proxy. Using
    # truthiness (`if unit_value_gbp`) fabricated 120*8 = ₹960 for a ₹0 tenant.
    zero = ae.build_management_summary(machines, downtime, shifts, recs, unit_value_gbp=0)
    assert zero["estimated_loss_units"] == 207
    assert zero["estimated_loss_value"] == 0                # 207 lost units x ₹0, not 120*8
    assert zero["unit_value_gbp"] == 0
    # Downtime with no run time to convert it is unknown, not 0 units / ₹0.
    stopped = [_rec(runtime_minutes=0, planned_minutes=480, ideal_cycle_time_seconds=30,
                    total_count=0, good_count=0)]
    unknown = ae.build_management_summary(machines, downtime, shifts, stopped, unit_value_gbp=4.50)
    assert unknown["estimated_loss_units"] is None and unknown["estimated_loss_value"] is None
    print("PASS estimated_loss_value = lost units x rate; no rate -> None; ₹0 rate -> ₹0; no run time -> unknown")


def test_oee_direction_is_one_shared_definition_with_a_dead_band():
    """The single week-over-week OEE direction (shared by the recovery trend badge
    and the scorecard OEE delta). A sub-dead-band move is 'flat' so it can't read
    'down'/red on one exec surface and 'flat' on the other."""
    assert ae.OEE_TREND_DEAD_BAND == 2
    assert ae.oee_direction(69, 70) == "flat"     # -1: inside the dead-band
    assert ae.oee_direction(71, 70) == "flat"     # +1: inside the dead-band
    assert ae.oee_direction(68, 70) == "down"     # -2: at the edge -> moving
    assert ae.oee_direction(72, 70) == "up"       # +2: at the edge -> moving
    assert ae.oee_direction(70, None) is None     # no prior week
    print("PASS oee_direction: one shared WoW definition with a single dead-band")


def test_biggest_lever_picks_the_largest_gap_not_the_lowest_component():
    """THE 'component to fix first' contract, pinned directly.

    biggest_lever is a mandatory shared helper — the OEE summary's 'biggest drag'
    and the recovery read-model's 'biggest lever' both read it, so the dashboard
    never names two different levers on one page. Its contract is deliberately
    NOT 'the lowest raw component': it returns the component furthest below its
    OWN world-class target (WORLD_CLASS_COMPONENTS), so closing that gap buys the
    most. That is easy to 'simplify' into min(components) and silently invert the
    answer, and the recovery tests exercise the composed read-model rather than
    this ranking rule itself. Numbers are derived by hand from the targets.
    """
    # The targets this function ranks gaps against. Pinned so a change to them
    # (which moves the lever on every OEE surface) has to change this test too.
    assert ae.WORLD_CLASS_COMPONENTS == {"availability": 90, "performance": 95, "quality": 99}

    # The docstring's own example: availability 90 is AT its 90 target (gap 0),
    # performance 91 is 4 short of 95 (gap 4), quality 99 is AT 99 (gap 0). The
    # lever is performance — the only one with a gap — even though its raw % is
    # higher than availability's.
    assert ae.biggest_lever({"availability": 90, "performance": 91, "quality": 99}) == "performance"

    # The sharpest statement of 'not the lowest raw component'. Lowest raw here
    # is availability (88), but the gaps are availability 90-88=2, performance
    # 95-90=5, quality 99-98=1 — so the biggest gap, and the lever, is
    # performance, NOT the lowest-scoring availability.
    assert ae.biggest_lever({"availability": 88, "performance": 90, "quality": 98}) == "performance"

    # A single clear laggard: availability 50 (gap 40) dwarfs performance (gap 0)
    # and quality (gap 0).
    assert ae.biggest_lever({"availability": 50, "performance": 95, "quality": 99}) == "availability"

    # A missing component defaults to 0% (components.get(c, 0)) — a full gap to
    # its target — so an absent availability is the lever over two at-target
    # components present in the dict.
    assert ae.biggest_lever({"performance": 95, "quality": 99}) == "availability"

    print("PASS biggest_lever ranks by gap-to-own-target, not lowest raw component")


def test_biggest_lever_is_none_when_nothing_is_below_target():
    """No lever when every component is already at or above its world-class
    target: the function returns None (gap must be strictly > 0), so a world-class
    plant is not handed a spurious 'fix this' component. Mirrors the recovery
    read-model's at_world_class -> biggest_lever is None."""
    # Exactly at target on all three: every gap is 0 (not > 0) -> None.
    assert ae.biggest_lever({"availability": 90, "performance": 95, "quality": 99}) is None
    # Above target on all three: every gap is negative -> still None.
    assert ae.biggest_lever({"availability": 95, "performance": 99, "quality": 100}) is None
    print("PASS biggest_lever returns None when no component is below its target")


def test_biggest_lever_breaks_a_tie_deterministically():
    """When two or more components share the largest gap, the result is stable —
    it never flickers between runs. max() over the targets dict keeps the first
    key reaching the max in WORLD_CLASS_COMPONENTS order (availability, then
    performance, then quality), so an equal 5-point gap on all three resolves to
    availability. (test_recovery's tie case asserts the looser 'either is fine';
    this pins the exact, reproducible choice the raw helper makes.)"""
    # availability 85 (gap 5), performance 90 (gap 5), quality 94 (gap 5): all tie
    # at 5; the earliest in target order wins.
    assert ae.biggest_lever({"availability": 85, "performance": 90, "quality": 94}) == "availability"
    # availability 95 (gap -5) vs performance 90 (gap 5) vs quality 94 (gap 5):
    # the two tied gaps are performance and quality; performance comes first.
    assert ae.biggest_lever({"availability": 95, "performance": 90, "quality": 94}) == "performance"
    print("PASS biggest_lever breaks an equal-gap tie by target order, stably")


def test_build_management_summary_empty_is_safe():
    s = ae.build_management_summary([], [], [], [])
    assert s["top_loss_reason"] == "No data" and s["worst_machine"] == "No data"
    assert s["total_downtime_minutes"] == 0 and s["avg_oee"] == 0
    print("PASS build_management_summary returns safe defaults on empty input")


def test_build_smart_alerts_severity_and_dedup():
    machines = [SimpleNamespace(id=1, name="CNC-1", status="Breakdown", utilization=30),
                SimpleNamespace(id=2, name="CNC-2", status="Running", utilization=95)]
    # CNC-1: low OEE + high reject on its latest record.
    recs = [_rec(id=10, machine_id=1, machine=machines[0],
                 runtime_minutes=100, planned_minutes=480, ideal_cycle_time_seconds=5,
                 total_count=100, good_count=80, rejected_count=20)]
    downtime = [SimpleNamespace(machine_id=1, reason="Breakdown", duration="90m")]
    alerts = ae.build_smart_alerts(machines, recs, downtime)
    kinds = {(a["machine"], a["type"]) for a in alerts}
    assert ("CNC-1", "Breakdown") in kinds
    assert ("CNC-1", "Low Utilization") in kinds        # util 30 < 40 -> High
    assert any(a["type"] in ("OEE Degradation", "Low OEE") for a in alerts)
    assert ("CNC-1", "Quality Escalation") in kinds     # reject 20% > 8%
    assert ("CNC-1", "Downtime Escalation") in kinds    # 90 min > 60
    # dedup: no (machine, type) pair appears twice
    pairs = [(a["machine"], a["type"]) for a in alerts]
    assert len(pairs) == len(set(pairs)), pairs
    print(f"PASS build_smart_alerts raises the right severities and dedups ({len(alerts)} alerts)")


def test_build_smart_alerts_downtime_window_is_recent_not_caller_order():
    """The 'accumulated downtime recently' alert must reflect the MOST-RECENT
    logs no matter how the caller ordered the list. /alerts/smart passes them
    newest-first (id desc, limit 100); a positional [-50:] slice on that read the
    OLDEST 50 and missed recent downtime, while the report export (.all(),
    oldest-first) read the newest 50 — the same helper gave opposite windows.
    Sorting by id inside the helper makes the window order-independent."""
    machine = SimpleNamespace(id=1, name="CNC-1", status="Running", utilization=95)
    # 50 recent logs (ids 51..100), 1 min each = 50 min recent -> BELOW the 60 min
    # threshold, so no alert. 10 OLD logs (ids 1..10), 100 min each = 1000 min,
    # which WOULD fire if (wrongly) counted. Independently derived: recent = 50.
    recent = [SimpleNamespace(id=i, machine_id=1, reason="Minor stop", duration="1m")
              for i in range(51, 101)]
    old = [SimpleNamespace(id=i, machine_id=1, reason="Breakdown", duration="100m")
           for i in range(1, 11)]
    pool = recent + old
    for label, logs in [
        ("newest-first", sorted(pool, key=lambda l: l.id, reverse=True)),  # like /alerts/smart
        ("oldest-first", sorted(pool, key=lambda l: l.id)),                # like the report export
    ]:
        alerts = ae.build_smart_alerts([machine], [], logs)
        fired = any(a["type"] == "Downtime Escalation" for a in alerts)
        assert not fired, f"{label}: recent 50 logs = 50 min (<60) must NOT fire; the 1000 min is stale"

    # And when the RECENT logs themselves exceed 60 min, it fires in either order:
    # 50 x 2 min = 100 min recent.
    heavy = [SimpleNamespace(id=i, machine_id=1, reason="Breakdown", duration="2m")
             for i in range(51, 101)]
    for logs in (sorted(heavy, key=lambda l: l.id, reverse=True),
                 sorted(heavy, key=lambda l: l.id)):
        alerts = ae.build_smart_alerts([machine], [], logs)
        assert any(a["type"] == "Downtime Escalation" for a in alerts), "recent 100 min must fire"
    print("PASS build_smart_alerts downtime window = most-recent 50 logs, order-independent")


def test_build_smart_alerts_empty_downtime_is_safe():
    machine = SimpleNamespace(id=1, name="CNC-1", status="Running", utilization=95)
    alerts = ae.build_smart_alerts([machine], [], [])
    assert not any(a["type"] == "Downtime Escalation" for a in alerts)
    print("PASS build_smart_alerts is safe on empty downtime")


def test_build_smart_alerts_null_utilization_is_safe_and_honest():
    """utilization is Column(Integer, default=0) WITHOUT nullable=False, so a row
    written by raw SQL / a cleared update can be NULL. `None < 40` used to raise
    TypeError and 500 /alerts/smart. A NULL means "no reading", which is NOT a
    measured 0%: the engine must skip the utilization alert (not fabricate a
    'critically low at 0%' from the column default), while still firing the
    status-based alerts. Expected counts are derived by hand, not read back."""
    machines = [
        SimpleNamespace(id=1, name="No-Reading", status="Running", utilization=None),
        SimpleNamespace(id=2, name="Breakdown-No-Reading", status="Breakdown", utilization=None),
        SimpleNamespace(id=3, name="Genuinely-Low", status="Running", utilization=30),
    ]
    alerts = ae.build_smart_alerts(machines, [], [])          # no records, no downtime
    kinds = {(a["machine"], a["type"]) for a in alerts}

    # NULL-utilization machines raise NO "Low Utilization" alert (not a 0% one).
    assert ("No-Reading", "Low Utilization") not in kinds, kinds
    assert ("Breakdown-No-Reading", "Low Utilization") not in kinds, kinds
    # status-based alerts are unaffected by the missing reading.
    assert ("Breakdown-No-Reading", "Breakdown") in kinds, kinds
    # a real low reading still fires (util 30 < 40 -> High).
    assert ("Genuinely-Low", "Low Utilization") in kinds, kinds
    # exactly two alerts total: the breakdown + the one genuine low-utilization.
    assert len(alerts) == 2, alerts
    # no fabricated "0%" leaked into any message.
    assert not any("at 0%" in a["message"] for a in alerts), alerts
    print("PASS build_smart_alerts skips the utilization alert on a NULL reading (no crash, no fake 0%)")


def test_calculate_oee_floors_components_at_zero():
    # The ingest paths reject negative counts/minutes, but a legacy / raw-SQL row
    # can still hold one, and the ratio then goes NEGATIVE. The clamp is symmetric
    # (floor 0, cap 1) so a metric never prints below the floor the data supports.
    #
    # Negative good_count: quality -50/100 = -0.5 -> floored to 0. availability
    # 90/100 = .9 -> 90; performance (30*100)/(90*60)=3000/5400=.5556 -> 56;
    # oee = .9 * .5556 * 0 = 0 (was quality -50, oee -25 before the floor).
    neg_good = ae.calculate_oee_from_record(_rec(
        runtime_minutes=90, planned_minutes=100,
        ideal_cycle_time_seconds=30, total_count=100, good_count=-50,
    ))
    assert neg_good == {"availability": 90, "performance": 56,
                        "quality": 0, "oee": 0}, neg_good

    # Negative runtime_minutes is the subtle one: availability -100/100 = -1.0 and
    # performance 3000/-6000 = -0.5 are BOTH negative, and their product with
    # quality .9 is round(-1.0 * -0.5 * .9 * 100) = +45 — a fabricated positive OEE
    # from two negatives. Flooring each component at 0 collapses it to an honest 0.
    neg_runtime = ae.calculate_oee_from_record(_rec(
        runtime_minutes=-100, planned_minutes=100,
        ideal_cycle_time_seconds=30, total_count=100, good_count=90,
    ))
    assert neg_runtime == {"availability": 0, "performance": 0,
                           "quality": 90, "oee": 0}, neg_runtime
    print("PASS calculate_oee_from_record floors components at 0 (no negative/fake-positive OEE)")


def test_calculate_oee_coalesces_null_columns():
    # A legacy / raw-SQL / migration row can hold NULL in any of the five
    # count/minute columns despite their nullable=False constraint (not
    # retro-applied). The per-record view must coalesce them the way pooled_oee
    # already does (`... or 0`) instead of raising `None / int` and 500-ing
    # /oee/summary, /oee/trends, /reports/oee.csv and the alert paths.
    #
    # All five NULL -> every component 0 (no measured production).
    allnull = ae.calculate_oee_from_record(_rec(
        runtime_minutes=None, planned_minutes=None,
        ideal_cycle_time_seconds=None, total_count=None, good_count=None,
    ))
    assert allnull == {"availability": 0, "performance": 0, "quality": 0, "oee": 0}, allnull

    # NULL good_count only: availability 400/480 = .8333 -> 83, performance
    # (30*700)/(400*60) = 21000/24000 = .875 -> 88, quality 0/700 = 0 -> 0,
    # oee = .8333 * .875 * 0 = 0. (Independently derived, not tautological.)
    null_good = ae.calculate_oee_from_record(_rec(
        runtime_minutes=400, planned_minutes=480,
        ideal_cycle_time_seconds=30, total_count=700, good_count=None,
    ))
    assert null_good == {"availability": 83, "performance": 88,
                         "quality": 0, "oee": 0}, null_good

    # NULL runtime only: runtime -> 0 zeroes availability (0/480) and, via
    # runtime_seconds == 0, guards performance to 0; quality 690/700 = .9857 -> 99;
    # oee = 0 * 0 * .9857 = 0.
    null_runtime = ae.calculate_oee_from_record(_rec(
        runtime_minutes=None, planned_minutes=480,
        ideal_cycle_time_seconds=30, total_count=700, good_count=690,
    ))
    assert null_runtime == {"availability": 0, "performance": 0,
                            "quality": 99, "oee": 0}, null_runtime
    print("PASS calculate_oee_from_record coalesces NULL count/minute columns (no 500)")


def test_per_record_and_pooled_reconcile_on_null_row():
    # Rule-3: the per-record drill-down and the pooled headline of the SAME
    # NULL-column row must agree component-for-component (both read it as 0), so a
    # drill-down can't 500 while its headline quietly renders 0.
    rec = _rec(runtime_minutes=None, planned_minutes=None,
               ideal_cycle_time_seconds=None, total_count=None, good_count=None,
               rejected_count=None)
    per = ae.calculate_oee_from_record(rec)
    pooled = ae.pooled_oee([rec])
    for key in ("availability", "performance", "quality", "oee"):
        assert per[key] == pooled[key] == 0, (key, per, pooled)
    print("PASS per-record and pooled OEE reconcile at 0 on a NULL-column row")


def test_smart_alerts_null_reject_count_is_safe():
    # A NULL rejected_count with a real total_count made `None / total_count` raise
    # TypeError, 500-ing /alerts/smart and the intelligence-summary export even
    # though total_count guarded the divide. Coalesced, it reads as a 0 reject rate
    # (no quality alert), and the function returns cleanly.
    machine = SimpleNamespace(id=1, name="M1", status="Running", utilization=80)
    rec = _rec(id=1, machine_id=1, machine=None,
               runtime_minutes=400, planned_minutes=480, ideal_cycle_time_seconds=30,
               total_count=700, good_count=690, rejected_count=None)
    alerts = ae.build_smart_alerts([machine], [rec], [])
    assert isinstance(alerts, list)
    assert not any(a["type"] in ("Quality Escalation", "Quality Loss") for a in alerts), alerts
    print("PASS build_smart_alerts coalesces a NULL reject count (no 500, no fake quality alert)")


def test_pooled_oee_from_sums_floors_negative_at_zero():
    # A negative good in the pooled sums: quality -50/100 = -0.5 -> floored to 0.
    # availability 100/100 = 1.0 -> 100; performance 3000/(100*60)=.5 -> 50;
    # oee = 1.0 * .5 * 0 = 0 (was quality -50, oee -25 before the floor).
    p = ae.pooled_oee_from_sums(planned=100, runtime=100, total=100,
                                good=-50, ideal_seconds=3000, has_data=True)
    assert p == {"oee": 0, "availability": 100, "performance": 50,
                 "quality": 0, "has_data": True}, p
    print("PASS pooled_oee_from_sums floors a negative component at 0")


def test_per_record_and_pooled_reconcile_on_negative():
    # Rule-3 reconciliation: the per-record view and the pooled view of the SAME
    # single record must agree component-for-component — including on the floored
    # negative — so a drill-down can't disagree with its own headline.
    rec = _rec(runtime_minutes=100, planned_minutes=100,
               ideal_cycle_time_seconds=30, total_count=100, good_count=-50)
    per = ae.calculate_oee_from_record(rec)
    pooled = ae.pooled_oee([rec])
    for key in ("availability", "performance", "quality", "oee"):
        assert per[key] == pooled[key], (key, per, pooled)
        assert per[key] >= 0, (key, per)     # never below the floor
    print("PASS per-record and pooled OEE reconcile (and stay >= 0) on a negative row")


if __name__ == "__main__":
    test_parse_duration_to_minutes()
    test_calculate_oee_known_values()
    test_calculate_oee_zero_guards_and_perf_cap()
    test_calculate_oee_caps_availability_and_quality()
    test_build_shift_kpis()
    test_build_shift_kpis_null_outputs_are_safe_and_honest()
    test_management_summary_null_shift_outputs_reconcile_with_sql_sums()
    test_build_oee_trends_indexes_and_names_machines()
    test_build_oee_trends_coalesces_null_counts_to_reconcile_with_oee()
    test_normalize_downtime_reason()
    test_management_summary_null_reason_labels_unknown_not_null()
    test_management_summary_null_and_empty_reason_merge_into_one_bucket()
    test_build_management_summary()
    test_management_summary_uses_pooled_not_averaged_oee()
    test_estimated_loss_value_uses_unit_rate_when_given()
    test_oee_direction_is_one_shared_definition_with_a_dead_band()
    test_biggest_lever_picks_the_largest_gap_not_the_lowest_component()
    test_biggest_lever_is_none_when_nothing_is_below_target()
    test_biggest_lever_breaks_a_tie_deterministically()
    test_build_management_summary_empty_is_safe()
    test_build_smart_alerts_severity_and_dedup()
    test_build_smart_alerts_downtime_window_is_recent_not_caller_order()
    test_build_smart_alerts_empty_downtime_is_safe()
    test_build_smart_alerts_null_utilization_is_safe_and_honest()
    test_calculate_oee_floors_components_at_zero()
    test_calculate_oee_coalesces_null_columns()
    test_per_record_and_pooled_reconcile_on_null_row()
    test_smart_alerts_null_reject_count_is_safe()
    test_pooled_oee_from_sums_floors_negative_at_zero()
    test_per_record_and_pooled_reconcile_on_negative()
    print("ALL ANALYTICS-ENGINE TESTS PASSED")
