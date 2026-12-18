"""起動中に仕分け済みのオーダー行を識別する純粋関数。"""


def order_combination_key(selection: dict) -> tuple[str, str, str, str]:
    """内部便・受入・オーダーの組み合わせを返す。"""
    return tuple(
        str(selection.get(field) or "").strip()
        for field in ("便名", "ukeire", "受入", "オーダー")
    )


def completed_order_keys(data_mgr, selections: list, processing_succeeded: bool) -> set[tuple[str, str, str, str]]:
    """正常完了し、かつ対象明細が存在した選択組み合わせだけを返す。"""
    if not processing_succeeded:
        return set()

    return {
        order_combination_key(selection)
        for selection in selections
        if not data_mgr.filter_shipments([selection]).empty
    }


def visible_order_keys(
    data_mgr,
    order: str,
    routes_with_ukeire: list[dict],
    summary_mode: bool,
    selected_receipts: list[str],
    all_receipts: list[str],
) -> set[tuple[str, str, str, str]]:
    """一覧の1行が表す実在する便・受入・オーダーの組み合わせを返す。"""
    keys = set()
    for route_info in routes_with_ukeire:
        route = route_info["route"]
        ukeire = route_info.get("ukeire")
        if summary_mode:
            receipts = data_mgr.get_receipts_for_route_order(route, order, ukeire=ukeire)
        else:
            receipts = selected_receipts or all_receipts

        for receipt in receipts:
            orders = data_mgr.get_orders_for_route_receipt(route, receipt, ukeire=ukeire)
            if order in orders:
                keys.add(order_combination_key({
                    "便名": route,
                    "ukeire": ukeire,
                    "受入": receipt,
                    "オーダー": order,
                }))
    return keys


def is_order_completed(row_keys: set, completed_keys: set) -> bool:
    """一覧行が表す全組み合わせが完了している場合だけ True を返す。"""
    return bool(row_keys) and row_keys.issubset(completed_keys)
