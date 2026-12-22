import pandas as pd

from src.services import sorter

from src.services.process_assigner import (
    _pick_next_main_mountain,
    _time_to_seconds,
    _to_operational_timeline_secs,
    assign_processes_by_arrival_time,
    compute_proc_details,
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


def test_previous_lane_floor_keeps_subminute_seconds_in_final_plan():
    floor = 22 * 3600 + 5 * 60 + 30
    details = pd.DataFrame([{
        "山通番": 1,
        "移動工数": 600.0,
        "納入先": "日野",
        "NONYUHIBIN": "2026120706",
        "高さ": 300,
    }])
    master = pd.DataFrame([
        {"OData_納入先": "日野", "NONYUHIBIN": "05", "入車時間": "22:00", "セットありフラグ": ""},
        {"OData_納入先": "日野", "NONYUHIBIN": "06", "入車時間": "23:50", "セットありフラグ": ""},
    ])

    out = assign_processes_by_arrival_time(
        compute_proc_details(details), master,
        previous_lane_end_times={"メイン": floor},
        include_internal_times=True,
    )

    assert int(out.iloc[0]["_start_secs"]) >= floor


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


def test_rejects_mixes_when_removing_either_one_still_leaves_regression(monkeypatch):
    units = pd.DataFrame([
        {"山ID": 1, "_has_set_bin": False, "_has_regular_bin": True, "_床秒": 0},
        {"山ID": 2, "_has_set_bin": False, "_has_regular_bin": True, "_床秒": 0},
        {"山ID": 3, "_has_set_bin": False, "_has_regular_bin": True, "_床秒": 0},
        {"山ID": 4, "_has_set_bin": True, "_has_regular_bin": False, "_床秒": 0},
        {"山ID": 5, "_has_set_bin": True, "_has_regular_bin": False, "_床秒": 0},
    ])
    source_rows = pd.DataFrame({"key": ["A", "B", "C", "S1", "S2"]})
    id_map = {4: 1, 5: 2}
    evaluated_maps = []

    def regression_roots(
        source, candidate_units, candidate, group_cols, master, previous_lane_end_times=None,
    ):
        evaluated_maps.append(dict(candidate))
        return {3} if candidate else set()

    monkeypatch.setattr(sorter, "_regular_deadline_regression_roots", regression_roots)
    accepted = sorter._remove_set_mixes_that_delay_regular_bins(
        id_map,
        units,
        source_rows=source_rows,
        group_cols=["key"],
        master_df=pd.DataFrame(),
    )

    assert {4: 1} in evaluated_maps
    assert {5: 2} in evaluated_maps
    assert accepted == {}


def _fallback_unit(yama_id, height, *, has_set=False, pallet_count=1, truck="00:40", floor=0, deadline=100000):
    return {
        "山ID": yama_id,
        "高さ合計": height,
        "Max移動工数": 100,
        "_has_size1": True,
        "_has_size21": False,
        "_has_special_hinban": False,
        "_has_set_bin": has_set,
        "_has_regular_bin": not has_set,
        "_pallet_count": pallet_count,
        "納入先": f"vendor-{yama_id}",
        "NONYUHIBIN": "2026122101",
        "_truck_key": truck,
        "_area": "C15",
        "_row": "C15-A",
        "_床秒": floor,
        "_締切秒": deadline,
    }


def test_rechecks_single_regular_bin_after_set_mix_is_rejected(monkeypatch):
    units = pd.DataFrame([
        _fallback_unit(19, 1500, truck="23:35", floor=74700, deadline=84300),
        _fallback_unit(20, 810, truck="00:40", floor=42600, deadline=88200),
        _fallback_unit(30, 1560, has_set=True, truck="06:45", floor=78300, deadline=92100),
    ])
    monkeypatch.setattr(sorter, "_regular_deadline_regression_roots", lambda *args, **kwargs: set())

    result = sorter._reattach_rejected_set_mix_regular_singletons(
        {20: 30}, {}, units,
        source_rows=pd.DataFrame(), group_cols=["test"], master_df=pd.DataFrame(),
        height_cap=2450,
    )

    assert result == {20: 19}


def test_does_not_recheck_regular_unit_with_multiple_expanded_pallets(monkeypatch):
    units = pd.DataFrame([
        _fallback_unit(19, 1500),
        _fallback_unit(20, 1620, pallet_count=2),
        _fallback_unit(30, 1560, has_set=True),
    ])
    monkeypatch.setattr(sorter, "_regular_deadline_regression_roots", lambda *args, **kwargs: set())

    result = sorter._reattach_rejected_set_mix_regular_singletons(
        {20: 30}, {}, units,
        source_rows=pd.DataFrame(), group_cols=["test"], master_df=pd.DataFrame(),
        height_cap=2450,
    )

    assert result == {}


def test_recheck_keeps_single_regular_bin_when_no_existing_mountain_fits(monkeypatch):
    units = pd.DataFrame([
        _fallback_unit(19, 1700, truck="23:35", floor=74700, deadline=84300),
        _fallback_unit(20, 810, truck="00:40", floor=42600, deadline=88200),
        _fallback_unit(30, 1560, has_set=True, truck="06:45", floor=78300, deadline=92100),
    ])
    monkeypatch.setattr(sorter, "_regular_deadline_regression_roots", lambda *args, **kwargs: set())

    result = sorter._reattach_rejected_set_mix_regular_singletons(
        {20: 30}, {}, units,
        source_rows=pd.DataFrame(), group_cols=["test"], master_df=pd.DataFrame(),
        height_cap=2450,
    )

    assert result == {}


def test_recheck_rejects_addition_that_introduces_regular_deadline_regression(monkeypatch):
    units = pd.DataFrame([
        _fallback_unit(19, 1500, truck="23:35", floor=74700, deadline=84300),
        _fallback_unit(20, 810, truck="00:40", floor=42600, deadline=88200),
        _fallback_unit(30, 1560, has_set=True, truck="06:45", floor=78300, deadline=92100),
    ])

    def regression_roots(_source, _units, candidate, *_args, **_kwargs):
        return {candidate[20]} if 20 in candidate else set()

    monkeypatch.setattr(sorter, "_regular_deadline_regression_roots", regression_roots)

    result = sorter._reattach_rejected_set_mix_regular_singletons(
        {20: 30}, {}, units,
        source_rows=pd.DataFrame(), group_cols=["test"], master_df=pd.DataFrame(),
        height_cap=2450,
    )

    assert result == {}


def test_refill_does_not_create_new_regular_set_mix_after_safety_filter():
    pallets = pd.DataFrame([
        {
            "山通番": yama,
            "納入先": vendor,
            "NONYUHIBIN": bin_code,
            "高さ": 600,
            "移動工数": 10,
            "_is_size1": True,
            "_is_size21": False,
            "_has_special_hinban": False,
            "_truck_key": "truck-1",
            "_area": "area-1",
            "_row": "row-1",
            "_床秒": 22 * 3600,
            "_締切秒": 30 * 3600,
        }
        for yama, vendor, bin_code in [
            (1, "高岡", "2026101602"),
            (2, "織機", "2026101607"),
        ]
    ])
    units = pd.DataFrame([
        {"山通番": 1, "_has_set_bin": True, "_has_regular_bin": False, "_床秒": 22 * 3600},
        {"山通番": 2, "_has_set_bin": False, "_has_regular_bin": True, "_床秒": 22 * 3600},
    ])

    refilled = sorter._refill_yamas_per_truck(pallets, height_cap=1200, units=units)

    assert refilled.groupby("山通番")["納入先"].nunique().max() == 1
    assert refilled["山通番"].nunique() == 2
