import pandas as pd

from src.services.process_assigner import (
    _pick_next_main_mountain,
    _time_to_seconds,
    _to_operational_timeline_secs,
    assign_processes_by_arrival_time,
)


def _mountain(yama_no, arrival, deadline, *, set_only=False, regular_arrival=None, set_arrival=None):
    return {
        "山通番": yama_no,
        "引取工数_秒": 600,
        "締め切り_秒": deadline,
        "開始時間_秒": arrival,
        "通常便入車_秒": regular_arrival,
        "セット便入車_秒": set_arrival,
        "セット単独山": set_only,
    }


def test_earlier_regular_precedes_set_only_even_if_set_deadline_is_earlier():
    start = 22 * 3600 + 5 * 60
    regular_arrival = 23 * 3600 + 50 * 60
    set_arrival = 30 * 3600 + 45 * 60
    regular = _mountain(
        1, start, 25 * 3600, regular_arrival=regular_arrival
    )
    set_only = _mountain(
        2, start, 23 * 3600, set_only=True, set_arrival=set_arrival
    )

    chosen, prefetched = _pick_next_main_mountain(
        [regular, set_only], main_end_time=start, main_mountain_count=0, lane_floor=start
    )

    assert chosen["山通番"] == 1
    assert prefetched is False


def test_preexisting_safe_mixed_mountain_is_not_classified_as_set_only():
    regular = _mountain(
        1, 22 * 3600 + 5 * 60, 25 * 3600,
        regular_arrival=23 * 3600 + 50 * 60,
        set_arrival=30 * 3600 + 45 * 60,
    )
    set_only = _mountain(
        2, 22 * 3600 + 5 * 60, 23 * 3600,
        set_only=True, set_arrival=30 * 3600 + 45 * 60,
    )

    chosen, prefetched = _pick_next_main_mountain(
        [regular, set_only],
        main_end_time=22 * 3600 + 5 * 60,
        main_mountain_count=0,
        lane_floor=22 * 3600 + 5 * 60,
    )

    assert chosen["山通番"] == 1
    assert prefetched is False


def test_set_only_does_not_override_later_regular_when_it_arrives_first():
    early_set = _mountain(
        1, 22 * 3600 + 5 * 60, 23 * 3600,
        set_only=True, set_arrival=24 * 3600 + 6 * 3600,
    )
    later_regular = _mountain(
        2, 22 * 3600 + 5 * 60, 25 * 3600,
        regular_arrival=24 * 3600 + 7 * 3600,
    )
    later_set = _mountain(
        3, 22 * 3600 + 5 * 60, 26 * 3600,
        set_only=True, set_arrival=24 * 3600 + 8 * 3600,
    )

    chosen, prefetched = _pick_next_main_mountain(
        [early_set, later_regular, later_set],
        main_end_time=22 * 3600 + 5 * 60,
        main_mountain_count=0,
        lane_floor=22 * 3600 + 5 * 60,
    )

    assert chosen["山通番"] == 1
    assert prefetched is False


def test_set_only_does_not_fill_wait_before_earlier_regular_is_ready():
    start = 22 * 3600 + 5 * 60
    regular = _mountain(
        1, start + 20 * 60, 26 * 3600,
        regular_arrival=23 * 3600 + 50 * 60,
    )
    set_only = _mountain(
        2, start, 24 * 3600,
        set_only=True, set_arrival=30 * 3600 + 45 * 60,
    )

    chosen, prefetched = _pick_next_main_mountain(
        [regular, set_only], main_end_time=start, main_mountain_count=0, lane_floor=start
    )

    assert chosen["山通番"] == 1
    assert prefetched is False


def test_final_plan_keeps_regular_bins_first_and_flags_late_set_only_bin():
    master = pd.DataFrame([
        {"OData_納入先": "日野", "NONYUHIBIN": "05", "入車時間": "22:00", "セットありフラグ": ""},
        {"OData_納入先": "日野", "NONYUHIBIN": "06", "入車時間": "23:50", "セットありフラグ": ""},
        {"OData_納入先": "日野", "NONYUHIBIN": "07", "入車時間": "01:00", "セットありフラグ": ""},
        {"OData_納入先": "高岡", "NONYUHIBIN": "01", "入車時間": "05:00", "セットありフラグ": ""},
        {"OData_納入先": "高岡", "NONYUHIBIN": "02", "入車時間": "06:45", "セットありフラグ": "1"},
    ])
    details = pd.DataFrame([
        {"山通番": 1, "移動工数": 600.0, "納入先": "日野", "NONYUHIBIN": "2026101506", "高さ": 300},
        {"山通番": 2, "移動工数": 600.0, "納入先": "日野", "NONYUHIBIN": "2026101507", "高さ": 300},
        {"山通番": 3, "移動工数": 600.0, "納入先": "高岡", "NONYUHIBIN": "2026101602", "高さ": 300},
    ])

    out = assign_processes_by_arrival_time(details, master)
    out = out.copy()
    out["運用開始"] = out["実開始時間"].map(
        lambda value: _to_operational_timeline_secs(_time_to_seconds(str(value)))
    )
    out["運用終了"] = out.apply(
        lambda row: _to_operational_timeline_secs(_time_to_seconds(str(row["実終了時間"])))
        + (24 * 3600 if row["運用開始"] is not None and
           _to_operational_timeline_secs(_time_to_seconds(str(row["実終了時間"]))) < row["運用開始"] else 0),
        axis=1,
    )
    regular_rows = out[out["山通番"].isin([1, 2])]
    set_row = out[out["山通番"] == 3].iloc[0]

    assert int(regular_rows["運用終了"].max()) <= int(set_row["運用開始"])
    assert not regular_rows["締切超過"].astype(bool).any()
    # 順位は黙って逆転させず、締切に間に合わないセット山を既存列で警告する。
    assert bool(set_row["締切超過"])
