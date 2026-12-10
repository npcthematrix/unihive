r"""从 skills/SKILL.md 生成 UniHive 工具定义。

输出: config/tools_tdx_quant.yaml（顶层 tools: 列表）

规则：
- 解析 `### X.Y 标题 `method_name`` 标题（含反引号包裹的 method 名）
- 抓取紧随的 markdown 参数表（列: 参数 | 必填 | 类型 | 说明）
- 按方法名规则推断 dangerous: true
- 按方法名精确匹配推断 cache_ttl_key
- 缺表 method 仍写入（params=[]）

CLI:
- 默认：写入
- --dry-run：仅打印统计
- --check：与磁盘内容比对，不一致则 exit 1
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml


SKILL_PATH = Path("skills/SKILL.md")
OUTPUT_PATH = Path("config/tools_tdx_quant.yaml")


class CodegenParseError(Exception):
    pass


# ---------- dangerous 推断 ----------

_DANGEROUS_PREFIXES = (
    "order_", "cancel_order",
    "create_sector", "delete_sector", "rename_sector", "clear_sector",
)
_DANGEROUS_EXACT = frozenset({
    "send_message", "send_file", "send_warn", "send_bt_data",
    "send_user_block", "exec_to_tdx", "print_to_tdx",
    "refresh_cache", "refresh_kline", "download_file",
})
_DANGEROUS_STARTSWITH = ("formula_",)


def infer_dangerous(name: str) -> bool:
    if any(name.startswith(p) for p in _DANGEROUS_PREFIXES):
        return True
    if name in _DANGEROUS_EXACT:
        return True
    if any(name.startswith(p) for p in _DANGEROUS_STARTSWITH):
        return True
    return False


# ---------- cache_ttl_key 推断（精确方法名匹配） ----------

_CACHE_TTL_MAP: dict[str, str] = {
    # realtime_quote (10s)
    "get_market_snapshot": "realtime_quote",
    "get_more_info": "realtime_quote",
    "get_gp_one_data": "realtime_quote",
    # historical (3600s)
    "get_market_data": "historical",
    "get_divid_factors": "historical",
    "get_pricevol": "historical",
    # fundamentals (3600s)
    "get_financial_data": "fundamentals",
    "get_financial_data_by_date": "fundamentals",
    "get_stock_info": "fundamentals",
    "get_gb_info": "fundamentals",
    "get_gb_info_by_date": "fundamentals",
    "get_kzz_info": "fundamentals",
    "get_ipo_info": "fundamentals",
    "get_trackzs_etf_info": "fundamentals",
    "get_gpjy_value": "fundamentals",
    "get_gpjy_value_by_date": "fundamentals",
    "get_bkjy_value": "fundamentals",
    "get_bkjy_value_by_date": "fundamentals",
    "get_scjy_value": "fundamentals",
    "get_scjy_value_by_date": "fundamentals",
    # ticker_list (3600s)
    "get_stock_list": "ticker_list",
    "get_sector_list": "ticker_list",
    "get_user_sector": "ticker_list",
    "get_stock_list_in_sector": "ticker_list",
    "get_relation": "ticker_list",
    "get_match_stkinfo": "ticker_list",
    # workday (86400s)
    "get_trading_dates": "workday",
    "get_trading_calendar": "workday",
}


def infer_cache_ttl_key(name: str) -> str | None:
    return _CACHE_TTL_MAP.get(name)


# ---------- 解析 ----------

_METHOD_HEADING = re.compile(
    # 标题行允许反引号之后还有尾注 (如 `### 9.6 批量调用选股公式 `formula_process_mul_xg` ⭐推荐`)。
    # 旧正则用 \s*$ 锚行尾, 尾注会让整行匹配失败 —— 该小节于是被并进上一节,
    # 上一节的 section 里因此混入它的参数表 (formula_get_data 被塞进 10 个参数)。
    #
    # title 用 `*?` 而不是 `+?`: 有一批标题把方法名紧跟在编号后面
    # (`### 2.13 `get_pricevol`: ...`), 编号与反引号之间没有描述文字。
    # `+?` 要求至少一个字符, 这类小节整段被丢弃 —— get_pricevol /
    # get_match_stkinfo / formula_process_mul_exp / formula_get_all /
    # formula_get_info 五个方法因此从未出现在对外工具表里。
    r"^###\s+\d+\.\d+\s*(?P<title>[^`\n]*?)`(?P<name>[A-Za-z_][A-Za-z0-9_]*)`[^\n]*$",
    re.MULTILINE,
)
_PARAM_ROW = re.compile(
    r"^\|\s*(?P<name>[^|]+?)\s*\|\s*(?P<req>[^|]+?)\s*\|\s*(?P<type>[^|]+?)\s*\|\s*(?P<desc>[^|]+?)\s*\|\s*$",
    re.MULTILINE,
)
# Match `tq.method_name(...)` inside a ```python block; signature can span lines.
_PYTHON_SIG_RE = re.compile(
    r"```python\s*\n(?P<sig>tq\.[A-Za-z_][A-Za-z0-9_]*\([\s\S]*?\))\s*(?:->\s*[^\n]+)?\s*\n```",
    re.MULTILINE,
)
# Match a single param line inside the parens:
#   - `name: type` (required)
#   - `name: type = default` (optional)
#   - `name` (required, no type annotation — fallback "Any")
#   - `name = default` (optional, no type annotation — infer from default)
# Type may contain brackets (List[str], Optional[str]) — match up to `=` or `,` or end-of-line.
_PARAM_LINE_RE = re.compile(
    r"^\s*(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?:\s*:\s*(?P<type>[^=,#\n]+?))?"
    r"(?:\s*=\s*(?P<default>[^,\n#]+?))?\s*,?\s*$",
    re.MULTILINE,
)
# Bullet-list param description: `- `name`：desc` or `- `name`: desc`
_PARAM_BULLET_RE = re.compile(
    r"^[-*+]\s+`(?P<name>[A-Za-z_][A-Za-z0-9_]*)`\s*[：:]\s*(?P<desc>.+?)\s*$",
    re.MULTILINE,
)


def _extract_python_signature_params(section: str) -> list[dict]:
    """Parse `tq.method(...)` from the ```python block in `section`.

    Returns [{"name", "required", "type", "description"}, ...] preserving signature order.
    Description left empty — enriched later from bullet list or table.
    """
    sig_match = _PYTHON_SIG_RE.search(section)
    if not sig_match:
        return []
    sig = sig_match.group("sig")
    # Strip the leading `tq.method_name(` and trailing `)`
    paren_start = sig.find("(")
    paren_end = sig.rfind(")")
    if paren_start == -1 or paren_end == -1 or paren_end <= paren_start:
        return []
    args_block = sig[paren_start + 1:paren_end]
    if not args_block.strip():
        return []

    params: list[dict] = []
    # Split args by comma at top level (not inside brackets like List[str])
    depth = 0
    current = []
    for ch in args_block:
        if ch == "[" or ch == "(" or ch == "{":
            depth += 1
            current.append(ch)
        elif ch == "]" or ch == ")" or ch == "}":
            depth -= 1
            current.append(ch)
        elif ch == "," and depth == 0:
            params.append("".join(current))
            current = []
        else:
            current.append(ch)
    if current:
        params.append("".join(current))

    out: list[dict] = []
    for raw in params:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # Strip trailing comments
        if "#" in line:
            line = line.split("#", 1)[0].strip()
        m = _PARAM_LINE_RE.match(line)
        if not m:
            continue
        pname = m.group("name")
        ptype_raw = m.group("type")
        has_default = m.group("default") is not None
        default_val = m.group("default").strip() if has_default else None

        if ptype_raw is None or not ptype_raw.strip():
            # No type annotation — infer from default value
            if has_default:
                ptype = _infer_type_from_default(default_val)
            else:
                ptype = "Any"
        else:
            ptype = re.sub(r"\s+", "", ptype_raw.strip())

        out.append({
            "name": pname,
            "required": not has_default,
            "type": ptype,
            "description": "",
        })
    return out


def _infer_type_from_default(default_val: str) -> str:
    """Best-effort type inference for params without annotation."""
    v = default_val.strip()
    if v.startswith(("[", "list(")):
        return "List"
    if v.startswith(("{", "dict(")):
        return "Dict"
    if v.startswith(("'", '"')):
        return "str"
    if v.lower() in ("true", "false"):
        return "bool"
    if v.lower() in ("none", "null"):
        return "Optional"
    try:
        int(v)
        return "int"
    except ValueError:
        pass
    try:
        float(v)
        return "float"
    except ValueError:
        pass
    return "Any"


def _extract_bullet_descriptions(section: str) -> dict[str, str]:
    """Parse `- `param_name`：desc` bullet items into {param_name: desc}."""
    out: dict[str, str] = {}
    for m in _PARAM_BULLET_RE.finditer(section):
        out[m.group("name")] = m.group("desc").strip()
    return out

_METHOD_HEADING_ALT = re.compile(
    # 无编号小节: `#### 创建板块 `create_sector`` 与 `### `download_file``。
    # 之前只认四级标题, `### `download_file`` 整段被并进上一节 —— 既丢了
    # download_file 本身, 也把它的说明文字当成了 get_subscribe_hq_stock_list
    # 的描述 (后者小节里只有一行签名, 没有正文)。
    # 三级标题里 `### `tq.initialize(...)`` 这类不会被误判: name 后面紧跟的是
    # `.` 而不是结尾的 `, 整行不匹配。
    # 必须排除带编号的标题 (`### 2.1 获取K线行情 `get_market_data``) —— 那些
    # 由上面的 _METHOD_HEADING 负责, 两边都匹配会报 duplicate method。
    r"^#{3,4}\s+(?!\d+\.\d+\s)(?P<title>[^`\n]*?)`(?P<name>[A-Za-z_][A-Za-z0-9_]*)`\s*$",
    re.MULTILINE,
)


def _all_method_headings(text: str) -> list[tuple[str, str, int, int, int]]:
    """返回 [(method_name, heading_title, heading_start, heading_end, section_end), ...]。"""
    matches: list[tuple[int, str, str, int]] = []
    for m in _METHOD_HEADING.finditer(text):
        matches.append((m.start(), m.group("name"), m.group("title").strip()))
    for m in _METHOD_HEADING_ALT.finditer(text):
        matches.append((m.start(), m.group("name"), m.group("title").strip()))
    matches.sort(key=lambda x: x[0])
    result: list[tuple[str, str, int, int, int]] = []
    for i, (start, name, title) in enumerate(matches):
        heading_end = matches[i + 1][0] if i + 1 < len(matches) else len(text)
        section_end = matches[i + 1][0] if i + 1 < len(matches) else len(text)
        # heading_end = end of THIS heading line; section_end = start of NEXT heading
        # We need end of heading line — find first newline after start
        nl = text.find("\n", start)
        if nl == -1:
            nl = len(text)
        result.append((name, title, start, nl, section_end))
    return result


def parse_skill_md(text: str) -> list[dict]:
    """返回 [{"name", "description", "params"}, ...]，按文档顺序。"""
    methods: list[dict] = []
    headings = _all_method_headings(text)
    if not headings:
        return methods

    for name, heading_title, _heading_start, heading_end, section_end in headings:
        section = text[heading_end:section_end]

        description = heading_title or name
        in_code_fence = False
        for line in section.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("```"):
                in_code_fence = not in_code_fence
                continue
            if in_code_fence:
                continue
            if stripped.startswith("|"):
                break
            if stripped.startswith("#"):
                continue
            if stripped.startswith("**"):
                continue
            # Skip bullet-list lines (markdown list items starting with -, *, +)
            if stripped[:2] in ("- ", "* ", "+ "):
                continue
            # Skip blockquote lines
            if stripped.startswith(">"):
                continue
            # Skip horizontal rules (---, ***, ___)
            if stripped in ("---", "***", "___"):
                continue
            description = stripped.rstrip("：:")
            break

        table_lines: list[str] = []
        for line in section.splitlines():
            if line.lstrip().startswith("|"):
                table_lines.append(line)
            elif table_lines:
                break

        params: list[dict] = []
        first_block = "\n".join(table_lines)
        _VALID_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
        for row in _PARAM_ROW.finditer(first_block):
            cells = row.groupdict()
            pname = cells["name"].strip()
            if not pname or set(pname) <= {"-", ":"}:
                continue
            if pname in {"参数", "字段"} or "字段" in pname or "返回" in pname:
                continue
            if not _VALID_IDENT.match(pname):
                continue
            params.append({
                "name": pname,
                "required": cells["req"].strip().upper() in ("Y", "YES", "TRUE", "是", "✓"),
                "type": cells["type"].strip(),
                "description": cells["desc"].strip(),
            })

        # Fallback: no params table → parse Python signature in the ```python block
        if not params:
            params = _extract_python_signature_params(section)

        # Enrich empty descriptions from bullet list (`- `name`：desc`)
        if any(not p["description"] for p in params):
            bullet_map = _extract_bullet_descriptions(section)
            for p in params:
                if not p["description"] and p["name"] in bullet_map:
                    p["description"] = bullet_map[p["name"]]

        methods.append({
            "name": name,
            "description": description,
            "params": params,
        })

    seen: set[str] = set()
    for m in methods:
        if m["name"] in seen:
            raise CodegenParseError(f"duplicate method: {m['name']}")
        seen.add(m["name"])
    return methods


# ---------- enum 提取 ----------

# 说明文字里出现这些词，表示后面跟的是“示例 / 格式 / 默认值”，不是封闭取值集合
_ENUM_EXAMPLE_MARKERS = ("如", "例如", "比如", "格式", "示例", "默认", "参考")

# 路径 / URL / 表达式碎片 / 列表字面量都不可能是枚举值
_ENUM_ATOM_BLOCKED_CHARS = "/\\:*()[]{}<>=!&|、，"


def _clean_enum_atom(atom: str) -> str | None:
    """规范化单个内联代码值；不是枚举候选时返回 None。"""
    value = atom.strip()
    # 文档常写作 `'1d'` / `"front"`，去掉包裹引号
    while len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    if not value or " " in value:
        return None
    if any(ch in value for ch in _ENUM_ATOM_BLOCKED_CHARS):
        return None
    if value[0].isupper():
        return None
    if "_" in value and value.replace("_", "").islower():
        return None
    if value in ("Y", "N", "Yes", "No", "y", "n"):
        return None
    return value


def extract_enum_from_description(desc: str) -> list[str] | None:
    """从说明文字提取真正的枚举取值。

    只有“封闭取值集合”才应生成 enum。文档里的示例值 / 格式占位符
    （如 `'600519.SH'`、`'YYYYMMDD'`、`'http://...'`）绝不能当成枚举，否则生成 Literal
    后真实入参会被 pydantic 拒绝。
    """
    if "`" not in desc:
        return None
    first = desc.find("`")
    if any(marker in desc[:first] for marker in _ENUM_EXAMPLE_MARKERS):
        return None
    values: set[str] = set()
    for atom in re.findall(r"`([^`]+)`", desc):
        value = _clean_enum_atom(atom)
        if value:
            values.add(value)
    # 只有一个候选值几乎总是“默认值 / 示例”，不是枚举
    if len(values) < 2:
        return None
    return sorted(values)


# ---------- 类型规范化 ----------

_UNSET = object()

# 无法跨 MCP JSON 边界传递的 Python 形参类型 (callable 等), 生成时直接丢弃。
# 调用链 getattr(tq, tool)(**arguments) 拿不到回调, 这类参数只能走默认值。
_DROPPED_TYPES = frozenset({"function", "callable", "Callable", "typing.Callable"})

# 按 (方法, 参数) 的精确覆盖: 源文档 (skills/SKILL.md) 丢了泛型实参/注解,
# 以文档说明里的真实语义补齐。None 表示该参数不对外发布。
_TYPE_OVERRIDES: dict[str, dict[str, str | None]] = {
    "subscribe_hq": {
        # Python 回调函数, MCP 侧无法表达; tq.subscribe_hq(callback=None)
        # 退化为只订阅不回调, 参数直接不出现在对外 schema。
        "callback": None,
    },
    "print_to_tdx": {
        # df_list 实际是 DataFrame 列表; MCP 边界最近似为对象数组
        # (tqcenter 仍需要真正的 DataFrame, 见工具描述; 这里只保证 schema 诚实)。
        "df_list": "List[dict]",
        "jsn_filenames": "List[str]",   # JSON 文件名列表, 长度等于 df_list
        "vertical": "int",             # 纵向排列组数, 与 horizontal 二选一
        "horizontal": "int",           # 横向排列组数 (优先级更高)
        "height": "List[str]",         # 各 gridctrl 高度, 如 ["0.4","0.6"]
        "table_names": "List[str]",    # 各组表格标题列表
    },
    "formula_set_data": {
        # formula_format_data 格式化后的结构化数据, 非字符串数组
        "stock_data": "List[dict]",
    },
}


def normalize_param_type(method: str, param_name: str, raw_type: str | None) -> str | None:
    """把源文档的类型写法规范化为注册器可识别的 spec 类型。

    返回 None 表示该参数应被丢弃 (无法跨 MCP 边界表达)。
    """
    override = _TYPE_OVERRIDES.get(method, {}).get(param_name, _UNSET)
    if override is not _UNSET:
        return override
    if raw_type in _DROPPED_TYPES:
        return None
    if raw_type == "List":
        # 文档常见裸 List (= []), 元素语义均为 str; 数组边界行为与 List[str] 一致
        return "List[str]"
    if raw_type == "Optional":
        # 仅出现在 "x = None" 且无注解的兜底推断; MCP 边界实际按 str 透传
        return "str"
    return raw_type or "str"


def coerce_enum(type_name: str, values: list[str]) -> list | None:
    """把文档里抓到的枚举值转成参数类型上的真实取值；不适用时返回 None。

    文档一律用反引号写取值，数值参数也写成 ``0``/``1``。直接把字符串塞进
    Literal 会生成**字符串枚举**，两头都不通：
    - 调用方按 int 传 → pydantic 以 "Input should be '0'" 打回
      （实测 ``formula_set_data(dividend_type=1)`` 校验失败）；
    - 调用方照 schema 传 ``"1"`` → tqcenter 的 ``type(value) is not int``
      判定非法，静默返回 ``{}``。

    所以 int 参数要转成 int 枚举；List/Dict/bool 这类参数上的「枚举」是文档
    里的取值说明（如 ``bs_flag_list`` 的 0=买 1=卖），不是封闭集合，直接丢弃
    —— 否则 Literal 会把 List[str] 整个换掉，传数组必然校验失败。
    """
    if type_name == "str":
        return values
    if type_name == "int":
        try:
            return sorted(int(v) for v in values)
        except ValueError:
            return None
    return None


# ---------- 构造 spec ----------

def build_tool_specs(methods: list[dict]) -> list[dict]:
    specs: list[dict] = []
    for m in methods:
        name = m["name"]
        params_out: list[dict] = []
        for p in m["params"]:
            normalized_type = normalize_param_type(name, p["name"], p["type"])
            if normalized_type is None:
                continue  # 无法跨 MCP 边界表达 (如 callback), 走 tq 默认值
            param: dict = {
                "name": p["name"],
                "required": p["required"],
                "type": normalized_type,
                "description": p["description"],
            }
            enum_vals = extract_enum_from_description(p["description"])
            if enum_vals:
                enum_vals = coerce_enum(normalized_type, enum_vals)
            if enum_vals:
                param["enum"] = enum_vals
            params_out.append(param)
        specs.append({
            "name": name,
            "description": m["description"] or "",
            "routing": name,
            "upstream_tool_mapping": {"tdx_quant": name},
            "cache_ttl_key": infer_cache_ttl_key(name),
            "dangerous": infer_dangerous(name),
            "params": params_out,
        })
    return specs


# ---------- 输出 ----------

def render_yaml(specs: list[dict]) -> str:
    body = yaml.safe_dump(
        {"tools": specs},
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    return (
        f"# Auto-generated from skills/SKILL.md\n"
        f"# DO NOT EDIT — re-run scripts/gen_tdx_quant_tools.py\n"
        f"{body}"
    )


# ---------- CLI ----------

def _stats(specs: list[dict]) -> str:
    dangerous = sum(1 for s in specs if s["dangerous"])
    cached = sum(1 for s in specs if s["cache_ttl_key"])
    return f"{len(specs)} methods ({dangerous} dangerous, {cached} cacheable)"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--skill-path", default=str(SKILL_PATH))
    parser.add_argument("--output", default=str(OUTPUT_PATH))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)

    skill = Path(args.skill_path)
    if not skill.exists():
        print(f"SKILL.md not found: {skill}", file=sys.stderr)
        return 2
    text = skill.read_text(encoding="utf-8")

    try:
        methods = parse_skill_md(text)
    except CodegenParseError as e:
        print(f"Parse error: {e}", file=sys.stderr)
        return 1

    specs = build_tool_specs(methods)
    out = render_yaml(specs)

    print(_stats(specs))

    if args.dry_run:
        return 0

    if args.check:
        existing = Path(args.output).read_text(encoding="utf-8") if Path(args.output).exists() else ""
        if existing != out:
            print(f"drift detected: {args.output}", file=sys.stderr)
            return 1
        return 0

    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(out, encoding="utf-8")
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
