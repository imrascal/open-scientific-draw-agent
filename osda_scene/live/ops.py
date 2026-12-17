# SPDX-License-Identifier: GPL-3.0-or-later
"""实时会话的增量操作：add / patch / remove / reorder。

只负责元素级结构变更，不碰画布与样式；合法性由 Session 用 scene schema 复核。
所有函数都不修改入参，失败时抛 OpError，调用方据此拒绝整条 op。
"""

from __future__ import annotations

import copy
from typing import Any

EDIT_OPS = ("add", "patch", "remove", "reorder")

_ALLOWED_KEYS = {
    "add": {"op", "element"},
    "patch": {"op", "id", "set", "unset"},
    "remove": {"op", "id"},
    "reorder": {"op", "order"},
}


class OpError(ValueError):
    """op 结构或语义不合法。"""


def _check_keys(op: dict[str, Any]) -> str:
    name = op.get("op")
    if not isinstance(name, str) or name not in _ALLOWED_KEYS:
        raise OpError(f"未知 op: {name!r}；可用 {', '.join(_ALLOWED_KEYS)}")
    extra = set(op) - _ALLOWED_KEYS[name]
    if extra:
        raise OpError(f"{name} 含未知字段: {', '.join(sorted(extra))}")
    return name


def _index_of(elements: list[dict[str, Any]], element_id: str) -> int:
    for index, el in enumerate(elements):
        if el.get("id") == element_id:
            return index
    raise OpError(f"元素不存在: {element_id}")


def _require_id(op: dict[str, Any]) -> str:
    element_id = op.get("id")
    if not isinstance(element_id, str) or not element_id:
        raise OpError("op 缺少字符串 id")
    return element_id


def apply_op(elements: list[dict[str, Any]], order: list[str],
             op: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """应用一条编辑 op，返回 (新 elements, 新 order, 受影响 id)。

    入参不会被修改：需要改动的元素会先深拷贝。
    """
    name = _check_keys(op)
    new_elements = list(elements)
    new_order = list(order)

    if name == "add":
        element = op.get("element")
        if not isinstance(element, dict):
            raise OpError("add 需要 element 对象")
        element_id = element.get("id")
        if not isinstance(element_id, str) or not element_id:
            raise OpError("add 的元素缺少字符串 id")
        if "type" not in element:
            raise OpError(f"add 的元素 {element_id} 缺少 type")
        if any(el.get("id") == element_id for el in elements):
            raise OpError(f"元素 id 已存在: {element_id}")
        new_elements.append(copy.deepcopy(element))
        return new_elements, new_order, [element_id]

    if name == "patch":
        element_id = _require_id(op)
        changes = op.get("set") or {}
        unset = op.get("unset") or []
        if not isinstance(changes, dict):
            raise OpError("patch 的 set 必须是对象")
        if not isinstance(unset, list) or not all(isinstance(k, str) for k in unset):
            raise OpError("patch 的 unset 必须是字符串数组")
        for key in ("id", "type"):
            if key in changes:
                raise OpError(f"patch 不允许修改 {key}；请删除后重新 add")
            if key in unset:
                raise OpError(f"patch 不允许删除 {key}")
        index = _index_of(new_elements, element_id)
        target = copy.deepcopy(new_elements[index])
        for key in unset:
            target.pop(key, None)
        target.update(copy.deepcopy(changes))
        new_elements[index] = target
        return new_elements, new_order, [element_id]

    if name == "remove":
        element_id = _require_id(op)
        index = _index_of(new_elements, element_id)
        new_elements.pop(index)
        new_order = [eid for eid in new_order if eid != element_id]
        return new_elements, new_order, [element_id]

    order_value = op.get("order")
    if not isinstance(order_value, list) or not all(isinstance(v, str) for v in order_value):
        raise OpError("reorder 的 order 必须是字符串数组")
    if len(set(order_value)) != len(order_value):
        raise OpError("reorder 的 order 含重复 id")
    new_order = list(order_value)
    return new_elements, new_order, []
