"""Static extraction only. The submitted source is never executed."""
import json
import math
import os
import re
import subprocess
from pathlib import Path

import tree_sitter_lua
from tree_sitter import Language, Parser

SDK = json.loads(Path("schemas/sdk.json").read_text(encoding="utf-8"))
SCHEMA = json.loads(Path("schemas/index.schema.json").read_text(encoding="utf-8"))
IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,63}")
SEMVER = re.compile(SCHEMA["definitions"]["version"]["pattern"])
CONTROL = re.compile(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069\ufeff]")
FUNCTION = object()


class Rejected(ValueError):
    """Only fixed, author-facing messages belong here."""


def require(condition, reason):
    if not condition:
        raise Rejected(reason)


def text(value, length, field):
    require(isinstance(value, str) and value.strip() and value == value.strip()
            and not CONTROL.search(value) and len(value.encode("utf-16-le")) <= 2 * length,
            f"请检查 {field} 的文本格式和长度。")
    return value


def children(node):
    return [n for n in node.named_children if n.type not in ("comment", "empty_statement")]


def literal(node, locals_, depth=0):
    require(depth <= 10, "请简化声明的嵌套层级。")
    kind = node.type
    value = node.text.decode("utf-8")
    if kind == "identifier" and value in locals_:
        return locals_[value]
    if kind == "function_definition":
        return FUNCTION
    if kind in ("true", "false"):
        return kind == "true"
    if kind == "string":
        if value.startswith("["):
            edge = value.index("[", 1) + 1
            return re.sub(r"^(?:\r\n|\n|\r)", "", value[edge:-edge])
        require(not re.search(r"""\\[^'"\\]""", value), "声明文本仅支持引号、反斜线转义。")
        return re.sub(r"""\\(['"\\])""", r"\1", value[1:-1])
    if kind in ("number", "unary_expression") and re.fullmatch(
            r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", value):
        require(len(value) <= 32, "声明数字过长。")
        number = float(value) if any(c in value for c in ".eE") else int(value)
        require(math.isfinite(number), "声明数字必须有限。")
        return number
    if kind == "table_constructor":
        entries, array = {}, []
        for field in children(node):
            key = field.child_by_field_name("name")
            item = literal(field.child_by_field_name("value"), locals_, depth + 1)
            if key is None:
                array.append(item)
            else:
                if key.type == "string":
                    name = literal(key, locals_, depth + 1)
                else:
                    require(key.type == "identifier" and not field.text.startswith(b"["),
                            "声明字段名必须是固定名称。")
                    name = key.text.decode("utf-8")
                require(name not in entries, "声明中有重复字段。")
                entries[name] = item
        require(not (array and entries), "声明不能混用数组和对象。")
        return entries or array
    raise Rejected("请使用字面值、局部常量和具名或内联函数声明插件。")


def manifest(source):
    require(0 < len(source) <= 65536 and b"\0" not in source
            and not source.startswith((b"\x1b", b"\xef\xbb\xbf", b"#")),
            "请提交不含 BOM 的 UTF-8 Lua 源码，最大 64 KiB。")
    try:
        source.decode("utf-8")
    except UnicodeDecodeError:
        raise Rejected("请将 Lua 文件保存为 UTF-8。") from None
    # luac -p only compiles in memory. No received bytecode, no Lua interpreter.
    luac = Path(os.environ["RUNNER_TEMP"]) / f"lua-{SDK['lua']}/src/luac"
    check = subprocess.run([luac, "-p", "-"], input=source, capture_output=True, timeout=5,
                           env={"LANG": "C", "PATH": "/usr/bin:/bin"})
    require(check.returncode == 0, "Lua 5.5 语法检查失败，请用 SDK 检查后重新投稿。")
    root = Parser(Language(tree_sitter_lua.language())).parse(source).root_node
    nodes = children(root)
    require(not root.has_error and nodes and nodes[-1].type == "return_statement",
            "请在文件末尾直接返回插件声明表，使用工坊支持的静态声明语法。")
    local = {}
    for node in nodes[:-1]:
        require(node.children[0].type == "local", "顶层只允许局部函数、局部常量和最终返回表。")
        if node.type == "function_declaration":
            name = node.child_by_field_name("name")
            value = FUNCTION
        else:
            require(node.type == "variable_declaration" and len(children(node)) == 1,
                    "不支持的顶层声明。")
            assign = children(node)[0]
            require(assign.type == "assignment_statement" and len(children(assign)) == 2,
                    "顶层局部变量需要初始值。")
            left, right = children(assign)
            require(len(children(left)) == len(children(right)) == 1, "请分别声明每个局部变量。")
            name = children(left)[0]
            value = literal(children(right)[0], local)
        require(name is not None and name.type == "identifier", "顶层名称无效。")
        key = name.text.decode("utf-8")
        require(key not in local, "顶层局部名称重复。")
        local[key] = value
    returned = children(nodes[-1])
    require(len(returned) == 1 and len(children(returned[0])) == 1,
            "顶层必须只返回一个插件表。")
    result = literal(children(returned[0])[0], local)
    require(isinstance(result, dict), "顶层必须返回插件表。")
    return result


def names(table, key, choices=None, limit=128):
    values = table.get(key, [])
    require(isinstance(values, list) and len(values) <= limit and all(
        isinstance(v, str) and IDENTIFIER.fullmatch(v) and (choices is None or v in choices)
        for v in values) and len(set(values)) == len(values), f"请检查 {key} 的条目、数量和重复值。")
    return set(values)


def records(table, key, id_field, count, id_length=64):
    items = table.get(key, [])
    require(isinstance(items, list) and len(items) <= count and all(
        isinstance(row, dict) and isinstance(row.get(id_field), str)
        and IDENTIFIER.fullmatch(row[id_field]) and len(row[id_field]) <= id_length
        for row in items) and len({row[id_field] for row in items}) == len(items),
        f"请检查 {key} 的标识和数量。")
    return items


def validate(m):
    require(type(m.get("api")) is int and m["api"] == SDK["api"], "仅支持 Yuri API 1。")
    require(IDENTIFIER.fullmatch(text(m.get("id"), 64, "id")), "插件 ID 无效。")
    text(m.get("name"), 48, "name")
    require(SEMVER.fullmatch(text(m.get("version"), 24, "version")), "版本号须为 X.Y.Z。")
    require(type(m.get("resident", False)) is bool, "resident 须为布尔值。")
    hooks = names(m, "hooks", SDK["hooks"])
    permissions = names(m, "permissions", SCHEMA["definitions"]["plugin"]["properties"]["permissions"]["items"]["enum"], 16)
    require(hooks and all(m.get(h) is FUNCTION for h in hooks), "每项 hooks 都需要对应的函数。")
    methods = names(m, "methods", SDK["methods"])
    events = names(m, "events", SDK["events"])
    require(bool(events) == ("event" in hooks), "events 与 event 入口需要同时声明。")
    require(bool(methods) == ("result" in hooks) and hooks != {"result"},
            "宿主调用需要 methods、result 和触发入口。")
    require("task.after" not in methods or "task.due" in events, "延迟任务缺少 task.due。")
    sources = names(m, "contentSources", SDK["sources"])
    names(m, "contentTypes", {kind for s in sources for kind in SDK["sources"][s][1]})
    names(m, "contentFields", SDK["fields"])
    require((sources and "content" in hooks) or (
        "content" not in hooks and "content.read" not in permissions and
        not {"contentSources", "contentFields", "contentTypes"}.intersection(m)),
        "content 与 contentSources 需要同时声明。")
    required = {p for key, values in [("hooks", hooks), ("methods", methods), ("events", events)]
                for value in values for p in SDK[key][value]}
    required.update(p for s in sources for p in SDK["sources"][s][0])
    require(required <= permissions, "声明的权限不足以使用这些入口或方法。")
    require(not (permissions & {"service.read", "service.bind", "message.receive", "message.send"}
                 and permissions.intersection(SDK["externalExclusive"])),
            "外部服务或消息权限不能与私人数据和本地媒体权限同时申请。")
    via_source = {p for s in sources for p in SDK["sources"][s][0]}
    queries = methods & {"data.query", "data.batch"}
    require(not ((permissions - via_source) & {"dynamics.read", "live.read"}) and
            ("watchLater.read" not in permissions - via_source or queries),
            "订阅权限缺少对应的内容来源。")
    require(not ((permissions - via_source) & {"history.read", "favorites.read", "following.read"})
            or queries or hooks & {"page", "action", "widget"}, "私人数据缺少相应入口。")
    slots = records(m, "services", "key", 4, 48)
    for slot in slots:
        require(len(slot) == 2, "服务只能包含 key 和 purpose。")
        text(slot.get("purpose"), 64, "purpose")
    require(bool(methods & {"service.bind", "service.readBound", "service.bindings", "service.revoke"}) == bool(slots)
            and (not slots or "service.bind" in methods), "临时服务缺少绑定或声明。")
    topics = names(m, "messageTopics", limit=8)
    require(not topics or (max(map(len, topics)) <= 48 and
            ("message.share" in methods or "message.received" in events)), "请检查消息主题。")
    keys = records(m, "shortcuts", "id", 16)
    for key in keys:
        text(key.get("label"), 48, "shortcuts.label")
    require((not keys or "action" in hooks) and ("action" not in hooks or keys or hooks & {"page","widget"}),
            "快捷操作需要 action 入口和可用的触发方式。")
    require(type(m.get("storageKiB", 8)) is int and 8 <= m.get("storageKiB", 8) <= 64,
            "storageKiB 须为 8 至 64 的整数。")
    require(("interval" in m) == ("timer" in hooks) and
            type(m.get("interval", 1)) is int and 1 <= m.get("interval", 1) <= 86400,
            "timer 需要 1 至 86400 秒的整数间隔。")
    for opt in records(m, "options", "key", 16):
        text(opt.get("label"), 48, "options.label")
        mode, val = opt.get("type"), opt.get("value")
        low, high, step = opt.get("min", 0), opt.get("max", 100), opt.get("step", 1)
        require(all(type(n) in (int, float) and abs(n) <= 1000000 for n in (low, high, step))
                and low < high and 0 < step <= high - low and (high - low) / step <= 10000,
                "请检查选项的数值范围及步进。")
        require((mode == "bool" and type(val) is bool)
                or (mode == "number" and type(val) in (int,float) and low <= val <= high)
                or (mode == "text" and isinstance(val,str) and not CONTROL.search(val)
                    and len(val.encode("utf-16-le")) <= 320), "选项类型或默认值无效。")
