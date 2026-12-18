# -*- coding: utf-8 -*-
"""起動中の仕分け済みオーダー識別テスト"""

import pandas as pd

from src.app.order_status import (
    completed_order_keys,
    is_order_completed,
    order_combination_key,
    visible_order_keys,
)
from src.services.data_loader import DataManager


def _build_manager() -> DataManager:
    shipments = pd.DataFrame([
        {"納入先": "KVC", "UKEIRE": "B7", "NONYUHIBIN": "01"},
        {"納入先": "KVC", "UKEIRE": "B3", "NONYUHIBIN": "01"},
        {"納入先": "KVC", "UKEIRE": "B7", "NONYUHIBIN": "20261219-01"},
        {"納入先": "日野", "UKEIRE": "A", "NONYUHIBIN": "01"},
    ])
    places = pd.DataFrame([
        {"便名": "KVC", "受入": "B7"},
        {"便名": "KVC", "受入": "B3"},
        {"便名": "日野", "受入": "A"},
    ])
    return DataManager(shipments, places)


def _selection(route: str, receipt: str, order: str, ukeire: str = "") -> dict:
    return {"便名": route, "受入": receipt, "オーダー": order, "ukeire": ukeire}


def test_completed_keys_require_success_and_matching_detail_rows():
    manager = _build_manager()
    b7 = _selection("KVC", "B7", "01", "B7")
    missing = _selection("KVC", "B3", "07", "B3")

    assert completed_order_keys(manager, [b7], processing_succeeded=False) == set()
    assert completed_order_keys(manager, [missing], processing_succeeded=True) == set()
    assert completed_order_keys(manager, [b7, missing], processing_succeeded=True) == {
        order_combination_key(b7)
    }


def test_aggregated_order_row_requires_every_route_receipt_combination():
    manager = _build_manager()
    route_infos = [
        {"route": "KVC", "ukeire": "B7"},
        {"route": "KVC", "ukeire": "B3"},
    ]
    row_keys = visible_order_keys(
        manager, "01", route_infos, True, [], []
    )
    b7_key = order_combination_key(_selection("KVC", "B7", "01", "B7"))
    b3_key = order_combination_key(_selection("KVC", "B3", "01", "B3"))

    assert row_keys == {b7_key, b3_key}
    assert not is_order_completed(row_keys, {b7_key})
    assert is_order_completed(row_keys, {b7_key, b3_key})


def test_same_order_number_on_other_route_or_full_order_identifier_does_not_match():
    manager = _build_manager()
    kvc_key = order_combination_key(_selection("KVC", "B7", "01", "B7"))
    hino_keys = visible_order_keys(
        manager, "01", [{"route": "日野", "ukeire": None}], True, [], []
    )
    dated_keys = visible_order_keys(
        manager, "20261219-01", [{"route": "KVC", "ukeire": "B7"}], True, [], []
    )

    assert hino_keys == {order_combination_key(_selection("日野", "A", "01"))}
    assert dated_keys == {
        order_combination_key(_selection("KVC", "B7", "20261219-01", "B7"))
    }
    assert not is_order_completed(hino_keys, {kvc_key})
    assert not is_order_completed(dated_keys, {kvc_key})
