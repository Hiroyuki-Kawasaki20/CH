# -*- coding: utf-8 -*-
"""通常便優先の山生成から工程割当・Excel出力までの統合検証。"""

import json

import pandas as pd
import pytest

from src.models.constants import PROC_MAIN, PROC_OVERFLOW, PROC_RELIEF
from src.services.bin_time_rules import build_bin_time_map, unit_floor_deadline
from src.services import sorter
from tests.test_mixed_20261204_synthetic import (
    _final_plan_and_export,
    _takaoka02_hino06_case,
)


PREVIOUS = {PROC_MAIN: 22 * 3600 + 5 * 60, PROC_RELIEF: 22 * 3600 + 5 * 60}
DOWNSTREAM_PREVIOUS = {
    PROC_MAIN: 22 * 3600 + 5 * 60,
    PROC_RELIEF: 22 * 3600 + 30 * 60,
    PROC_OVERFLOW: 22 * 3600 + 30 * 60,
}


def _assert_excel_has_exact_shipments(exported, shipments, tmp_path, name):
    path = tmp_path / name
    exported.to_excel(path, index=False)
    readback = pd.read_excel(path)
    actual = [
        (item["OData__x7d0d__x5165__x5148_"], item["NONYUHIBIN"], item["UKEIRE"])
        for raw in readback["GroupedData"]
        for item in json.loads(raw)
    ]
    expected = list(zip(shipments["納入先"], shipments["NONYUHIBIN"], shipments["UKEIRE"]))
    assert sorted(actual) == sorted(expected)
    assert len(actual) == len(set(actual))
    return readback


def _downstream_deadline_case():
    master = pd.DataFrame([
        ("日野EH", "05", "21:00", ""),
        ("日野EH", "06", "22:40", ""),
        ("三菱", "01", "21:20", ""),
        ("三菱", "02", "22:44", ""),
        ("高岡", "01", "21:35", ""),
        ("高岡", "02", "06:45", "1"),
    ], columns=["OData_納入先", "NONYUHIBIN", "入車時間", "セットありフラグ"])
    shipments = pd.DataFrame([
        {"HINBAN": "A", "サイズ種類": "1", "NONYUHIBIN": "2026120706",
         "納入先": "日野EH", "SYUKKASAKI": "日野EH", "UKEIRE": "06",
         "ストア": "L12-D-8", "高さ": 900, "移動工数": 72.9, "PLANKANBANSU": 1},
        {"HINBAN": "B", "サイズ種類": "1", "NONYUHIBIN": "2026120702",
         "納入先": "三菱", "SYUKKASAKI": "三菱", "UKEIRE": "02",
         "ストア": "C12-B-6", "高さ": 1700, "移動工数": 72.9, "PLANKANBANSU": 1},
        {"HINBAN": "S", "サイズ種類": "1", "NONYUHIBIN": "2026120702",
         "納入先": "高岡", "SYUKKASAKI": "高岡", "UKEIRE": "K5",
         "ストア": "L13-D-8", "高さ": 900, "移動工数": 72.9, "PLANKANBANSU": 1},
    ])
    shipments.loc[shipments["HINBAN"] == "A", "移動工数"] = 345
    shipments.loc[shipments["HINBAN"].isin(["B", "S"]), "移動工数"] = 1000
    return shipments, master


def test_mixed_work_must_not_create_downstream_regular_deadline_overflow(tmp_path, monkeypatch):
    observed_regressions = []
    observed_candidate_schedule = []
    original_regression_check = sorter._regular_deadline_regression_roots

    def capture_regression_check(source_rows, units, id_map, group_cols, master_df, **kwargs):
        regressions = original_regression_check(
            source_rows, units, id_map, group_cols, master_df, **kwargs,
        )
        rows_with_ids = source_rows.merge(
            units[group_cols + ["山ID"]], on=group_cols, how="left",
        )
        observed_regressions.append({
            (str(row["HINBAN"]), int(row["山ID"]))
            for _, row in rows_with_ids.iterrows()
            if int(row["山ID"]) in regressions
        })
        if ("B", 1) in observed_regressions[-1]:
            parent = {int(yama_id): int(yama_id) for yama_id in units["山ID"]}

            def find(yama_id):
                while parent[yama_id] != yama_id:
                    parent[yama_id] = parent[parent[yama_id]]
                    yama_id = parent[yama_id]
                return yama_id

            for child, target in id_map.items():
                parent[find(int(child))] = find(int(target))
            rows_with_ids["_candidate_id"] = rows_with_ids["山ID"].map(
                lambda yama_id: find(int(yama_id)),
            )
            previous = kwargs.get("previous_lane_end_times")
            baseline_plan = sorter.assign_processes_by_arrival_time(
                sorter.compute_proc_details(
                    rows_with_ids.assign(山通番=rows_with_ids["山ID"]),
                ),
                master_df,
                previous_lane_end_times=previous,
            ).set_index("山通番")
            candidate_plan = sorter.assign_processes_by_arrival_time(
                sorter.compute_proc_details(
                    rows_with_ids.assign(山通番=rows_with_ids["_candidate_id"]),
                ),
                master_df,
                previous_lane_end_times=previous,
            ).set_index("山通番")
            observed_candidate_schedule.append((
                baseline_plan.loc[1, "実終了時間"],
                candidate_plan.loc[find(1), "実開始時間"],
                candidate_plan.loc[find(1), "実終了時間"],
                bool(candidate_plan.loc[find(1), "締切超過"]),
            ))
        return regressions

    monkeypatch.setattr(sorter, "_regular_deadline_regression_roots", capture_regression_check)
    shipments, master = _downstream_deadline_case()
    regular_only = shipments.loc[shipments["HINBAN"] != "S"].copy()
    baseline_display, _, baseline, _ = _final_plan_and_export(regular_only, master, DOWNSTREAM_PREVIOUS)
    display, _, assigned, exported = _final_plan_and_export(shipments, master, DOWNSTREAM_PREVIOUS)

    assert baseline_display["山通番"].nunique() == 2
    assert display["山通番"].nunique() == 3
    assert not display.groupby("山通番")["_is_set_bin"].nunique().gt(1).any()

    baseline_by_hinban = {
        str(display_row["HINBAN"]): baseline.loc[
            baseline["山通番"] == display_row["山通番"]
        ].iloc[0]
        for _, display_row in baseline_display.iterrows()
    }
    final_by_hinban = {
        str(display_row["HINBAN"]): assigned.loc[
            assigned["山通番"] == display_row["山通番"]
        ].iloc[0]
        for _, display_row in display.iterrows()
    }
    assert baseline_by_hinban["A"]["実開始時間"] == final_by_hinban["A"]["実開始時間"] == "22:05"
    assert baseline_by_hinban["B"]["実開始時間"] == final_by_hinban["B"]["実開始時間"]
    assert not baseline_by_hinban["A"]["締切超過"]
    assert not baseline_by_hinban["B"]["締切超過"]
    assert not final_by_hinban["A"]["締切超過"]
    assert not final_by_hinban["B"]["締切超過"]
    assert final_by_hinban["B"]["実開始時間"] >= final_by_hinban["A"]["実終了時間"]
    assert any(("B", 1) in check for check in observed_regressions)
    assert ("22:33", "22:30", "22:49", True) in observed_candidate_schedule
    set_row = final_by_hinban["S"]
    assert set_row["実開始時間"] >= final_by_hinban["B"]["実終了時間"]

    effective_floor, effective_deadline = unit_floor_deadline(
        "三菱", "2026120702", "22:44", build_bin_time_map(master), "02",
    )
    assert effective_floor == 21 * 3600 + 30 * 60
    assert effective_deadline == 22 * 3600 + 34 * 60
    assert baseline_by_hinban["B"]["実終了時間"] == "22:33"
    assert not baseline_by_hinban["B"]["締切超過"]

    readback = _assert_excel_has_exact_shipments(
        exported, shipments, tmp_path, "downstream-deadline-rejected-mix.xlsx",
    )
    assert len(readback) == 3
    assert sorted(readback["引取開始時間"].tolist()) == sorted(
        row["実開始時間"] for row in final_by_hinban.values()
    )


@pytest.mark.parametrize("missing_plan", ["baseline", "candidate"])
def test_unjudgeable_set_mix_is_rejected_when_deadline_column_is_missing(
    tmp_path, monkeypatch, missing_plan,
):
    shipments, master = _takaoka02_hino06_case()
    regular_only = shipments.loc[shipments["HINBAN"] != "SYNTH-T"].copy()
    baseline_display, _, baseline, _ = _final_plan_and_export(regular_only, master, PREVIOUS)
    original_assign = sorter.assign_processes_by_arrival_time
    call_count = 0
    missing_column_observed = []
    observed_plan_yama_counts = []

    def assign_with_missing_deadline_column(*args, **kwargs):
        nonlocal call_count
        result = original_assign(*args, **kwargs)
        plan = "baseline" if call_count % 2 == 0 else "candidate"
        call_count += 1
        observed_plan_yama_counts.append(result["山通番"].nunique())
        if plan == missing_plan:
            missing_column_observed.append(plan)
            result = result.drop(columns=["締切超過"], errors="ignore")
        return result

    monkeypatch.setattr(sorter, "assign_processes_by_arrival_time", assign_with_missing_deadline_column)
    display, _, assigned, exported = _final_plan_and_export(shipments, master, PREVIOUS)

    assert missing_column_observed
    assert observed_plan_yama_counts[:2] == [2, 1]
    assert display["山通番"].nunique() == 2
    assert not display.groupby("山通番")["_is_set_bin"].nunique().gt(1).any()
    regular_yama = display.loc[~display["_is_set_bin"].astype(bool), "山通番"].iloc[0]
    set_yama = display.loc[display["_is_set_bin"].astype(bool), "山通番"].iloc[0]
    regular_row = assigned.loc[assigned["山通番"] == regular_yama].iloc[0]
    set_row = assigned.loc[assigned["山通番"] == set_yama].iloc[0]
    baseline_row = baseline.loc[
        baseline["山通番"] == baseline_display["山通番"].iloc[0]
    ].iloc[0]
    assert regular_row["実開始時間"] == baseline_row["実開始時間"]
    assert set_row["実開始時間"] >= regular_row["実終了時間"]

    readback = _assert_excel_has_exact_shipments(
        exported, shipments, tmp_path, f"unjudgeable-mix-{missing_plan}.xlsx",
    )
    assert len(readback) == 2


def test_takaoka02_set_mixes_safely_with_hino06_through_final_excel(tmp_path):
    shipments, master = _takaoka02_hino06_case()
    regular_only = shipments.loc[shipments["HINBAN"] != "SYNTH-T"].copy()
    baseline_display, _, baseline, _ = _final_plan_and_export(regular_only, master, PREVIOUS)
    display, _, assigned, exported = _final_plan_and_export(shipments, master, PREVIOUS)

    assert display["山通番"].nunique() == 1
    assert set(display["HINBAN"]) == set(shipments["HINBAN"])
    assert display["_is_set_bin"].astype(bool).any()
    assert (~display["_is_set_bin"].astype(bool)).any()
    mixed_yama = display["山通番"].iloc[0]
    baseline_yama = baseline_display["山通番"].iloc[0]
    mixed_row = assigned.loc[assigned["山通番"] == mixed_yama].iloc[0]
    baseline_row = baseline.loc[baseline["山通番"] == baseline_yama].iloc[0]
    assert mixed_row["山工程"] == PROC_MAIN
    assert mixed_row["実開始時間"] == baseline_row["実開始時間"] == "22:05"
    assert mixed_row["実終了時間"] == "22:14"
    assert not mixed_row["締切超過"]

    readback = _assert_excel_has_exact_shipments(
        exported, shipments, tmp_path, "takaoka02-hino06-safe-mix.xlsx",
    )
    assert len(readback) == 1
    assert readback.iloc[0]["工程"] == "1工程"
    assert readback.iloc[0]["引取開始時間"] == "22:05"
    assert not readback.iloc[0]["締切超過"]


@pytest.mark.parametrize(
    ("set_work", "previous_takaoka_arrival", "expected_set_start", "set_overflow"),
    [
        (72.9, "23:50", "24:00", False),
        (4000, "21:35", "23:31", False),
        (20000, "21:35", "22:05", True),
    ],
    ids=[
        "regular-waits-for-set-floor",
        "mixed-work-crosses-break-and-delays-regular",
        "set-work-exceeds-effective-deadline",
    ],
)
def test_unsafe_set_mix_is_deferred_until_after_regular_plan(
    tmp_path, set_work, previous_takaoka_arrival, expected_set_start, set_overflow,
):
    shipments, master = _takaoka02_hino06_case(set_work, previous_takaoka_arrival)
    regular_only = shipments.loc[shipments["HINBAN"] != "SYNTH-T"].copy()
    baseline_display, _, baseline, _ = _final_plan_and_export(regular_only, master, PREVIOUS)
    display, _, assigned, exported = _final_plan_and_export(shipments, master, PREVIOUS)

    assert display["山通番"].nunique() == 2
    assert not display.groupby("山通番")["_is_set_bin"].nunique().gt(1).any()
    regular_yama = display.loc[~display["_is_set_bin"].astype(bool), "山通番"].iloc[0]
    set_yama = display.loc[display["_is_set_bin"].astype(bool), "山通番"].iloc[0]
    regular_row = assigned.loc[assigned["山通番"] == regular_yama].iloc[0]
    set_row = assigned.loc[assigned["山通番"] == set_yama].iloc[0]
    baseline_row = baseline.loc[
        baseline["山通番"] == baseline_display["山通番"].iloc[0]
    ].iloc[0]

    assert regular_row["山工程"] == PROC_MAIN
    assert regular_row["実開始時間"] == baseline_row["実開始時間"] == "22:05"
    assert set_row["実開始時間"] == expected_set_start
    assert set_row["山工程"] == (PROC_OVERFLOW if set_overflow else PROC_MAIN)
    assert bool(set_row["締切超過"]) is set_overflow
    if set_work == 4000:
        assert set_row["実終了時間"] == "00:40"
    if set_overflow:
        assert set_row["実終了時間"] == "04:02"
        set_floor, effective_deadline = 21 * 3600 + 45 * 60, 25 * 3600 + 35 * 60
        completion = 28 * 3600 + 2 * 60
        assert set_floor < effective_deadline < completion

    readback = _assert_excel_has_exact_shipments(
        exported, shipments, tmp_path, f"unsafe-mix-{set_work}.xlsx",
    )
    details_by_row = {
        index: [entry["NONYUHIBIN"] for entry in json.loads(row["GroupedData"])]
        for index, row in readback.iterrows()
    }
    regular_excel = readback.loc[
        ["2026120706" in details_by_row[index] for index in readback.index]
    ].iloc[0]
    set_excel = readback.loc[
        ["2026120702" in details_by_row[index] for index in readback.index]
    ].iloc[0]
    assert regular_excel["工程"] == "1工程"
    assert regular_excel["引取開始時間"] == "22:05"
    assert bool(regular_excel["締切超過"]) is False
    assert set_excel["引取開始時間"] == expected_set_start
    assert set_excel["工程"] == ("あふれ" if set_overflow else "1工程")
    assert bool(set_excel["締切超過"]) is set_overflow
