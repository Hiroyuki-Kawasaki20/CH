"""Battery exchange must preserve the finalized schedule's timing constraints."""

import pandas as pd

from src.services.exporter import build_spo_export_df
from src.services.scheduler import insert_virtual_mountain_into_lane


def test_exchange_is_rejected_when_no_position_meets_its_time_window():
    start = 6 * 3600 + 25 * 60
    existing = {"山通番": 1, "開始時間_秒": start}

    result = insert_virtual_mountain_into_lane(
        main_lane_rows=[existing],
        relief_lane_rows=[],
        virtual_row={"山通番": -1, "引取工数_秒": 600, "開始時間_秒": start},
        work_map={1: 600, -1: 600},
        start_floor_map={1: start, -1: start},
        deadline_map={1: start + 600, -1: None},
        main_limit_end_secs=None,
        virtual_time_window=(start + 300, start + 540),
        lane_start_secs=start,
    )

    assert result["inserted"] is False


def test_relief_recalculation_uses_its_own_previous_end_floor():
    main_floor = 20 * 3600 + 9 * 60
    relief_floor = 21 * 3600 + 5 * 60
    deadline = 23 * 3600

    result = insert_virtual_mountain_into_lane(
        main_lane_rows=[{"山通番": 1, "開始時間_秒": main_floor}],
        relief_lane_rows=[],
        virtual_row={"山通番": -1, "引取工数_秒": 600, "開始時間_秒": main_floor},
        work_map={1: 900, -1: 600},
        start_floor_map={1: main_floor, -1: main_floor},
        deadline_map={1: deadline, -1: None},
        main_limit_end_secs=main_floor + 10 * 60,
        lane_start_secs=main_floor,
        relief_lane_start_secs=relief_floor,
    )

    assert result["inserted"] is True
    assert result["main_schedule_rows"][0]["start_secs"] >= main_floor
    moved = next(row for row in result["relief_schedule_rows"] if row["山通番"] == 1)
    assert moved["start_secs"] >= relief_floor


def test_exchange_uses_one_ten_minute_gap_without_overlapping_neighboring_mountains():
    start = 6 * 3600 + 25 * 60
    next_start = start + 30 * 60
    rows = [
        {"山通番": 1, "開始時間_秒": start},
        {"山通番": 2, "開始時間_秒": next_start},
    ]

    result = insert_virtual_mountain_into_lane(
        main_lane_rows=rows,
        relief_lane_rows=[],
        virtual_row={"山通番": -1, "引取工数_秒": 600, "開始時間_秒": start},
        work_map={1: 600, 2: 600, -1: 600},
        start_floor_map={1: start, 2: next_start, -1: start},
        deadline_map={1: start + 600, 2: next_start + 600, -1: None},
        main_limit_end_secs=None,
        lane_start_secs=start,
    )

    assert result["inserted"] is True
    assert result["insert_mode"] == "gap"
    schedule = result["main_schedule_rows"]
    virtual_rows = [row for row in schedule if row["山通番"] == -1]
    assert len(virtual_rows) == 1
    assert virtual_rows[0]["end_secs"] - virtual_rows[0]["start_secs"] == 600
    assert all(left["end_secs"] <= right["start_secs"] for left, right in zip(schedule, schedule[1:]))


def test_exchange_rejects_new_arrival_and_deadline_violations():
    start = 23 * 3600 + 5 * 60
    deadline = 23 * 3600 + 25 * 60
    result = insert_virtual_mountain_into_lane(
        main_lane_rows=[{"山通番": 1, "開始時間_秒": start}],
        relief_lane_rows=[],
        virtual_row={"山通番": -1, "引取工数_秒": 600, "開始時間_秒": start},
        work_map={1: 1200, -1: 600},
        start_floor_map={1: start, -1: start},
        deadline_map={1: deadline, -1: None},
        main_limit_end_secs=None,
        virtual_time_window=(start, deadline - 300),
        lane_start_secs=start,
        latest_start_map={1: 23 * 3600 + 35 * 60},
    )

    assert result["inserted"] is False


def test_exchange_keeps_internal_times_across_break_and_midnight():
    lane_start = 23 * 3600 + 5 * 60
    mountain_deadline = 24 * 3600 + 30 * 60
    result = insert_virtual_mountain_into_lane(
        main_lane_rows=[{"山通番": 1, "開始時間_秒": lane_start}],
        relief_lane_rows=[],
        virtual_row={"山通番": -1, "引取工数_秒": 600, "開始時間_秒": lane_start},
        work_map={1: 1800, -1: 600},
        start_floor_map={1: lane_start, -1: lane_start},
        deadline_map={1: mountain_deadline, -1: None},
        main_limit_end_secs=None,
        virtual_time_window=(lane_start, mountain_deadline),
        lane_start_secs=lane_start,
    )

    assert result["inserted"] is True
    schedule = result["main_schedule_rows"]
    mountain = next(row for row in schedule if row["山通番"] == 1)
    assert mountain["start_secs"] >= lane_start
    assert mountain["end_secs"] <= mountain_deadline
    assert mountain["end_secs"] > 24 * 3600


def test_relief_evacuated_mountain_is_checked_against_actual_pre_exchange_schedule():
    main_start = 23 * 3600 + 45 * 60
    actual_start = 22 * 3600 + 5 * 60
    actual_end = 23 * 3600 + 5 * 60
    arrival = 23 * 3600 + 35 * 60
    deadline = 23 * 3600 + 25 * 60

    request = {
        "main_lane_rows": [{"山通番": 21, "開始時間_秒": actual_start}],
        "relief_lane_rows": [],
        "virtual_row": {"山通番": -1, "引取工数_秒": 600, "開始時間_秒": 20 * 3600 + 5 * 60},
        "work_map": {21: 3600, -1: 600},
        "start_floor_map": {21: actual_start, -1: 20 * 3600 + 5 * 60},
        "deadline_map": {21: deadline, -1: None},
        "main_limit_end_secs": 24 * 3600,
        "lane_start_secs": main_start,
        "relief_lane_start_secs": main_start,
        "latest_start_map": {21: arrival},
    }
    reconstructed_only = insert_virtual_mountain_into_lane(**request)
    result = insert_virtual_mountain_into_lane(
        **request,
        baseline_schedule_map={21: {"start_secs": actual_start, "end_secs": actual_end}},
    )

    assert reconstructed_only["inserted"] is True
    assert result["inserted"] is False


def test_exchange_rejects_set_only_relief_start_before_regular_completion():
    start = 22 * 3600 + 5 * 60
    regular_end = start + 30
    request = {
        "main_lane_rows": [
            {"山通番": 1, "開始時間_秒": start},
            {"山通番": 2, "開始時間_秒": start},
        ],
        "relief_lane_rows": [],
        "virtual_row": {"山通番": -1, "引取工数_秒": 60, "開始時間_秒": start},
        "work_map": {1: 30, 2: 600, -1: 60},
        "start_floor_map": {1: start, 2: start, -1: start},
        "deadline_map": {1: start + 3600, 2: None, -1: None},
        "main_limit_end_secs": start + 90,
        "lane_start_secs": start,
        "relief_lane_start_secs": start,
    }

    unrestricted = insert_virtual_mountain_into_lane(**request)
    result = insert_virtual_mountain_into_lane(
        **request,
        priority_precedence_map={2: [1]},
    )

    assert unrestricted["inserted"] is True
    unrestricted_set = next(row for row in unrestricted["relief_schedule_rows"] if row["山通番"] == 2)
    assert unrestricted_set["start_secs"] < regular_end
    assert result["inserted"] is False


def test_exchange_keeps_set_only_after_regular_completion_when_safe():
    start = 22 * 3600 + 5 * 60
    request = {
        "main_lane_rows": [
            {"山通番": 1, "開始時間_秒": start},
            {"山通番": 2, "開始時間_秒": start},
        ],
        "relief_lane_rows": [],
        "virtual_row": {"山通番": -1, "引取工数_秒": 60, "開始時間_秒": start},
        "work_map": {1: 30, 2: 600, -1: 60},
        "start_floor_map": {1: start, 2: start, -1: start},
        "deadline_map": {1: start + 3600, 2: None, -1: None},
        "main_limit_end_secs": start + 90,
        "lane_start_secs": start,
        "relief_lane_start_secs": start + 30,
    }

    result = insert_virtual_mountain_into_lane(
        **request,
        priority_precedence_map={2: [1]},
    )

    assert result["inserted"] is True
    regular = next(row for row in result["main_schedule_rows"] if row["山通番"] == 1)
    set_only = next(row for row in result["relief_schedule_rows"] if row["山通番"] == 2)
    assert regular["end_secs"] == start + 30
    assert set_only["start_secs"] >= regular["end_secs"]


def test_unmatched_deadline_is_explicit_without_changing_default_off_export():
    details = pd.DataFrame([{
        "山通番": 1,
        "移動工数": 0,
        "ストア": "store-1",
        "納入先": "vendor-1",
        "NONYUHIBIN": "2026082806",
        "UKEIRE": "B7",
        "HINBAN": "A",
        "サイズ種類": "1",
        "高さ": 100,
    }])
    assignment = {1: "メイン"}

    default_export = build_spo_export_df(details, assignment)
    explicit_unknown_export = build_spo_export_df(
        details,
        assignment,
        deadline_unknown_yamas={1},
    )

    assert bool(default_export.iloc[0]["締切超過"]) is False
    assert bool(explicit_unknown_export.iloc[0]["締切超過"]) is True
