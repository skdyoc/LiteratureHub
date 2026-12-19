"""「设置」窗口的草稿模型(与 web/app.js 的 ``Settings`` 对象一一对应)。

改动先留在窗口里(草稿),点「应用 / 保存」才写回服务端:

- ``orig``  基线:服务端最后一次给的全貌里的值;
- ``draft`` 在窗口里改过、还没应用的值(键 → 值);密钥的「恢复默认」在这里记成 ``None``;
- 「未应用」= 草稿值与基线不同;「应用」只提交有变化的键。

保存失败(服务端一项都没写入)时,用户正在编辑的草稿**全部留着**——不能因为一项填错就把
其余改过的也弹回去;服务端回的是最新全貌,以它为准重设基线之后把草稿放回去。
"""
from __future__ import annotations

import json
from typing import Any


def _js_number(x: float) -> str:
    """JavaScript 的 String(number):整数不带小数点。"""
    if isinstance(x, float) and x.is_integer():
        return str(int(x))
    return str(x)


def st_same(a: Any, b: Any) -> bool:
    """两个取值在界面上算不算一样(bool / 数字 / 文本 / 列表 / 对象)。

    与页面的 ``stSame`` 同一套规则:数字与数字样式的文本按字符串比(表单里读回来的
    "90" 与配置里的 90 是一回事),列表 / 对象按 JSON 比。"""
    if a is None or b is None:
        return a is b and a is None           # JS: null only equals null
    a_bool, b_bool = isinstance(a, bool), isinstance(b, bool)
    if a_bool != b_bool:
        return False                          # JS 里布尔与数字是两种类型,不相等(Python 的 False == 0)
    if a_bool:
        return a is b
    if a == b:
        return True
    if isinstance(a, (int, float)) or isinstance(b, (int, float)):
        return _js_number(a) == _js_number(b)
    if isinstance(a, (dict, list)) or isinstance(b, (dict, list)):
        return json.dumps(a, ensure_ascii=False) == json.dumps(b, ensure_ascii=False)
    return False


def default_text(s: dict) -> str:
    """「默认 …」标签:按 default 现算,不靠手写(多选一显示选项名,列表 / 对象给简短概括)。"""
    d = s.get("default")
    kind = s.get("kind")
    if kind == "bool":
        return "开" if d else "关"
    if kind == "choice":
        for c in s.get("choices") or []:
            if str(c.get("value")) == str(d):
                return str(c.get("label"))
        return str(d)
    is_obj = d is not None and isinstance(d, (dict, list))
    if d is None or d == "" or (is_obj and not len(d)):
        return "空" if kind in ("list", "json") else "不设置"
    if kind == "list":
        return f"{len(d)} 项"
    t = json.dumps(d, ensure_ascii=False) if kind == "json" else _js_number(d) if isinstance(d, (int, float)) else str(d)
    return t[:60] + "…" if len(t) > 60 else t


def secret_state_text(s: dict, v: Any) -> str:
    if v is None:
        return "应用后将清除已保存的密钥(文件改名留底,不直接删)"
    if v:
        return "应用后将保存为新值"
    return f"已保存:{s.get('masked', '')}" if s.get("set") else "尚未保存"


class SettingsDraft:
    def __init__(self, data: dict | None = None):
        self.data: dict = {"groups": []}
        self.by_key: dict[str, dict] = {}
        self.orig: dict[str, Any] = {}
        self.draft: dict[str, Any] = {}
        if data is not None:
            self.adopt(data)

    def adopt(self, data: dict) -> None:
        """Take the service's full picture as the new baseline (drafts are not touched)."""
        self.data = data or {"groups": []}
        self.by_key = {}
        self.orig = {}
        for g in self.data.get("groups") or []:
            for s in g.get("switches") or []:
                self.by_key[s["key"]] = s
                self.orig[s["key"]] = "" if s.get("kind") == "secret" else s.get("value")

    @property
    def groups(self) -> list[dict]:
        return self.data.get("groups") or []

    def val(self, key: str) -> Any:
        return self.draft[key] if key in self.draft else self.orig.get(key)

    def changed(self) -> list[str]:
        return [k for k in self.orig if not st_same(self.val(k), self.orig[k])]

    def dirty_count(self, group: dict, changed: set) -> int:
        return sum(1 for s in group.get("switches") or [] if s["key"] in changed)

    def can_reset(self, s: dict, v: Any) -> bool:
        if s.get("kind") == "secret":
            return bool(s.get("set")) and v is not None
        return not st_same(v, s.get("default"))

    def pick_group(self, wanted: str | None) -> str | None:
        """group:分组名,或分组名的前缀(链路栏的「下载选项」传 "多源下载")。"""
        names = [g["name"] for g in self.groups]
        if wanted and wanted in names:
            return wanted
        if wanted:
            for n in names:
                if n.startswith(wanted):
                    return n
        return names[0] if names else None

    def reset_key(self, key: str) -> None:
        """「恢复默认」只是改窗口里的值,同样要点应用 / 保存才生效。"""
        s = self.by_key[key]
        self.draft[key] = None if s.get("kind") == "secret" else s.get("default")

    def set_from_control(self, key: str, value: Any) -> None:
        self.draft[key] = value

    def pending_values(self) -> dict:
        keys = self.changed()
        return {k: self.val(k) for k in keys}

    def keep_after_failure(self, before: dict) -> None:
        """Nothing was written: put the user's drafts back on top of the new baseline."""
        self.draft = dict(before)


def read_list(text: str) -> list[str]:
    """A list area: one item per line, blank lines dropped."""
    return [x.strip() for x in text.splitlines() if x.strip()]


def read_json(text: str):
    """A JSON area: blank = null; text that is not valid JSON is handed to the
    service unchanged, so that IT reports the precise reason."""
    t = text.strip()
    if not t:
        return None
    try:
        return json.loads(t)
    except ValueError:
        return text


def read_number(text: str):
    """A number box: blank stays blank, anything odd is handed over for the service to reject."""
    t = text.strip()
    if t == "":
        return ""
    try:
        return int(t)
    except ValueError:
        try:
            return float(t)
        except ValueError:
            return text
