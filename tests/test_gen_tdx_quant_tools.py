"""tests/test_gen_tdx_quant_tools.py — codegen 脚本测试。"""
import yaml

from scripts.gen_tdx_quant_tools import (
    parse_skill_md,
    infer_dangerous,
    infer_cache_ttl_key,
    build_tool_specs,
    render_yaml,
)


SAMPLE_SKILL = """# TdxQuant Skill Sample

> sample

## 二、行情数据接口

### 2.1 获取K线行情 `get_market_data`

```python
tq.get_market_data(
    field_list: List[str] = [],
    stock_list: List[str] = [],
    period: str = ''
) -> Dict
```

获取 K 线和历史行情数据。

**参数说明：**

| 参数 | 必填 | 类型 | 说明 |
|------|------|------|------|
| stock_list | Y | List[str] | 股票代码列表 |
| period | Y | str | K线周期，如 `1m`/`5m`/`1d` |
| count | N | int | 取最近 n 条 |
| dividend_type | N | str | 复权：`none`/`front`/`back`

**返回字段：**

| 字段 | 类型 | 说明 |
|------|------|------|
| Close | str | 收盘价 |

### 2.2 获取实时行情快照 `get_market_snapshot`

```python
tq.get_market_snapshot(stock_code: str, field_list: List = []) -> Dict
```

获取指定股票的最新行情快照数据。

**参数说明：**

| 参数 | 必填 | 类型 | 说明 |
|------|------|------|------|
| stock_code | Y | str | 证券代码 |
| field_list | N | List[str] | 指定字段 |

### 4.4 自定义板块管理

#### 创建板块 `create_sector`

**参数说明：**

| 参数 | 必填 | 类型 | 说明 |
|------|------|------|------|
| sector_name | Y | str | 板块名 |

#### 下单 `order_stock`

下单。

**参数说明：**

| 参数 | 必填 | 类型 | 说明 |
|------|------|------|------|
| account_id | Y | str | 账户句柄 |
| code | Y | str | 证券代码 |
"""


def test_parse_skill_md_extracts_methods():
    methods = parse_skill_md(SAMPLE_SKILL)
    names = [m["name"] for m in methods]
    assert "get_market_data" in names
    assert "get_market_snapshot" in names
    assert "create_sector" in names
    assert "order_stock" in names


def test_parse_skill_md_skips_code_fence_in_description():
    """Code fence lines must not leak into description. SKILL.md puts
    a ```python signature block right after the heading; description is
    the plain-text line AFTER the closing fence."""
    methods = parse_skill_md(SAMPLE_SKILL)
    gmd = next(m for m in methods if m["name"] == "get_market_data")
    assert gmd["description"] == "获取 K 线和历史行情数据。", (
        f"expected description after code fence, got: {gmd['description']!r}"
    )
    gms = next(m for m in methods if m["name"] == "get_market_snapshot")
    assert gms["description"] == "获取指定股票的最新行情快照数据。", (
        f"expected description after code fence, got: {gms['description']!r}"
    )


def test_parse_skill_md_extracts_params_from_python_signature():
    """When a method has no `| 参数 | 必填 | 类型 | 说明 |` table but
    does have a ```python signature, params must be parsed from the
    signature. SKILL.md only includes a params table for ~20% of methods;
    the rest are defined only by their Python signature."""
    skill = """# Sample

### 2.3 获取股票基础信息 `get_stock_info`

```python
tq.get_stock_info(
    stock_code: str,
    field_list: List = []
) -> Dict
```

获取股票基础信息。

"""
    methods = parse_skill_md(skill)
    g = next(m for m in methods if m["name"] == "get_stock_info")
    pnames = [p["name"] for p in g["params"]]
    assert pnames == ["stock_code", "field_list"], f"got {pnames}"
    stock_code = g["params"][0]
    assert stock_code["required"] is True, "stock_code has no default → required"
    assert stock_code["type"] == "str"
    field_list = g["params"][1]
    assert field_list["required"] is False, "field_list has default [] → optional"
    assert field_list["type"] == "List"


def test_parse_skill_md_handles_untyped_params():
    """Some SKILL.md methods omit type annotations (`df_list,` instead of
    `df_list: List`). The codegen must still extract name + required
    and infer a reasonable type."""
    skill = """# Sample

### 7.7 导出数据到通达信界面 `print_to_tdx`

```python
tq.print_to_tdx(
    df_list,
    sp_name="",
    jsn_filenames=None,
    vertical=None,
    count=0,
    flag=True
) -> None
```

导出 DataFrame 列表到通达信。
"""
    methods = parse_skill_md(skill)
    g = next(m for m in methods if m["name"] == "print_to_tdx")
    by_name = {p["name"]: p for p in g["params"]}
    assert by_name["df_list"]["required"] is True
    assert by_name["df_list"]["type"] == "Any"
    assert by_name["sp_name"]["required"] is False
    assert by_name["sp_name"]["type"] == "str"
    assert by_name["jsn_filenames"]["type"] == "Optional"
    assert by_name["count"]["type"] == "int"
    assert by_name["flag"]["type"] == "bool"


def test_parse_skill_md_enriches_param_desc_from_bullet_list():
    """When the signature gives name+type but no description, and the section
    contains `- `name`：desc` bullets, descriptions are filled from the bullets."""
    skill = """# Sample

#### 创建板块 `create_sector`

```python
tq.create_sector(block_code: str = '', block_name: str = '')
```

- `block_code`：板块简称（不能为空）
- `block_name`：板块显示名称（不能为空）

"""
    methods = parse_skill_md(skill)
    g = next(m for m in methods if m["name"] == "create_sector")
    by_name = {p["name"]: p for p in g["params"]}
    assert by_name["block_code"]["description"] == "板块简称（不能为空）", (
        f"got: {by_name['block_code']['description']!r}"
    )
    assert by_name["block_name"]["description"] == "板块显示名称（不能为空）"


def test_parse_skill_md_falls_back_to_heading_title_when_no_body():
    """When a method has no plain-text description line (just code fence +
    bullet list), description falls back to the heading title (e.g.
    '### 2.6 获取分红配送数据 `get_divid_factors`' → '获取分红配送数据')."""
    skill = """# Sample

### 2.6 获取分红配送数据 `get_divid_factors`

```python
tq.get_divid_factors(stock_code: str) -> pd.DataFrame
```

**返回 DataFrame 列：**
- `Type`：类型；`Bonus`：每10股分红

---

### 2.7 下一步 `next_method`

```python
tq.next_method() -> None
```

下一步描述。

"""
    methods = parse_skill_md(skill)
    gdf = next(m for m in methods if m["name"] == "get_divid_factors")
    # Must skip the --- horizontal rule AND the bullet list; fall back to heading title
    assert gdf["description"] == "获取分红配送数据", (
        f"expected heading-title fallback, got: {gdf['description']!r}"
    )
    nm = next(m for m in methods if m["name"] == "next_method")
    assert nm["description"] == "下一步描述。"


def test_parse_skill_md_extracts_params():
    methods = parse_skill_md(SAMPLE_SKILL)
    gmd = next(m for m in methods if m["name"] == "get_market_data")
    param_names = [p["name"] for p in gmd["params"]]
    assert "stock_list" in param_names
    assert "period" in param_names
    assert "count" in param_names
    assert "Close" not in param_names


def test_infer_dangerous_for_write_ops():
    assert infer_dangerous("order_stock") is True
    assert infer_dangerous("cancel_order_stock") is True
    assert infer_dangerous("create_sector") is True
    assert infer_dangerous("delete_sector") is True
    assert infer_dangerous("send_message") is True
    assert infer_dangerous("refresh_cache") is True
    assert infer_dangerous("formula_zb") is True


def test_infer_dangerous_for_read_ops():
    assert infer_dangerous("get_market_data") is False
    assert infer_dangerous("get_market_snapshot") is False
    assert infer_dangerous("get_user_sector") is False


def test_infer_cache_ttl_key_realtime():
    assert infer_cache_ttl_key("get_market_snapshot") == "realtime_quote"
    assert infer_cache_ttl_key("get_more_info") == "realtime_quote"
    assert infer_cache_ttl_key("get_gp_one_data") == "realtime_quote"


def test_infer_cache_ttl_key_historical():
    assert infer_cache_ttl_key("get_market_data") == "historical"
    assert infer_cache_ttl_key("get_divid_factors") == "historical"


def test_infer_cache_ttl_key_fundamentals():
    assert infer_cache_ttl_key("get_financial_data") == "fundamentals"
    assert infer_cache_ttl_key("get_stock_info") == "fundamentals"
    assert infer_cache_ttl_key("get_gpjy_value_by_date") == "fundamentals"


def test_infer_cache_ttl_key_ticker_list():
    assert infer_cache_ttl_key("get_stock_list") == "ticker_list"
    assert infer_cache_ttl_key("get_user_sector") == "ticker_list"


def test_infer_cache_ttl_key_workday():
    assert infer_cache_ttl_key("get_trading_dates") == "workday"
    assert infer_cache_ttl_key("get_trading_calendar") == "workday"


def test_infer_cache_ttl_key_null_for_writes():
    assert infer_cache_ttl_key("order_stock") is None
    assert infer_cache_ttl_key("send_message") is None
    assert infer_cache_ttl_key("subscribe_hq") is None
    assert infer_cache_ttl_key("formula_zb") is None


def test_build_tool_specs_uses_tdx_quant_upstream():
    methods = parse_skill_md(SAMPLE_SKILL)
    specs = build_tool_specs(methods)
    for spec in specs:
        assert spec["upstream_tool_mapping"] == {"tdx_quant": spec["name"]}


def test_render_yaml_includes_do_not_edit_header():
    methods = parse_skill_md(SAMPLE_SKILL)
    specs = build_tool_specs(methods)
    out = render_yaml(specs)
    assert "DO NOT EDIT" in out
    assert "gen_tdx_quant_tools.py" in out
    parsed = yaml.safe_load(out)
    assert "tools" in parsed
    assert len(parsed["tools"]) == len(specs)


def test_codegen_roundtrip_idempotent():
    methods = parse_skill_md(SAMPLE_SKILL)
    specs1 = build_tool_specs(methods)
    specs2 = build_tool_specs(methods)
    assert specs1 == specs2


class TestNormalizeParamType:
    """类型规范化: 让生成的 spec 与 tqcenter 实际形态/注册器边界一致。"""

    def test_bare_list_becomes_list_of_str(self):
        from scripts.gen_tdx_quant_tools import normalize_param_type
        assert normalize_param_type("get_more_info", "field_list", "List") == "List[str]"

    def test_list_of_list_passes_through(self):
        from scripts.gen_tdx_quant_tools import normalize_param_type
        assert normalize_param_type("send_bt_data", "data_list", "List[List[str]]") == "List[List[str]]"

    def test_dict_passes_through(self):
        from scripts.gen_tdx_quant_tools import normalize_param_type
        assert normalize_param_type("formula_format_data", "data_dict", "Dict") == "Dict"

    def test_none_default_optional_falls_back_to_str(self):
        from scripts.gen_tdx_quant_tools import normalize_param_type
        assert normalize_param_type("some_method", "mystery", "Optional") == "str"

    def test_function_type_dropped(self):
        from scripts.gen_tdx_quant_tools import normalize_param_type
        assert normalize_param_type("other", "cb", "function") is None

    def test_subscribe_callback_dropped_by_override(self):
        from scripts.gen_tdx_quant_tools import normalize_param_type
        assert normalize_param_type("subscribe_hq", "callback", "function") is None

    def test_print_to_tdx_overrides(self):
        from scripts.gen_tdx_quant_tools import normalize_param_type
        assert normalize_param_type("print_to_tdx", "df_list", "Any") == "List[dict]"
        assert normalize_param_type("print_to_tdx", "vertical", "Optional") == "int"
        assert normalize_param_type("print_to_tdx", "height", "Optional") == "List[str]"
        assert normalize_param_type("print_to_tdx", "table_names", "Optional") == "List[str]"

    def test_formula_set_data_stock_data_is_structured(self):
        from scripts.gen_tdx_quant_tools import normalize_param_type
        assert normalize_param_type("formula_set_data", "stock_data", "List") == "List[dict]"


def test_build_tool_specs_drops_unpassable_callback():
    """function 参数不进入对外 schema, 其余参数保留。"""
    methods = [{
        "name": "subscribe_hq",
        "description": "订阅",
        "params": [
            {"name": "stock_list", "required": True, "type": "List[str]", "description": "x"},
            {"name": "callback", "required": False, "type": "function", "description": "y"},
        ],
    }]
    specs = build_tool_specs(methods)
    param_names = [p["name"] for p in specs[0]["params"]]
    assert param_names == ["stock_list"]


class TestHeadingRecognition:
    """标题识别的三个坑: 编号后直接跟反引号、无编号的三级标题、两种规则重叠。

    这三条各对应一类真实事故 —— 小节被整段丢弃 (方法从工具表里消失) 或
    被并进上一节 (上一节的方法因此拿到下一节的描述和参数表)。
    """

    def test_numbered_heading_with_immediate_backtick(self):
        text = (
            "### 2.13 `get_pricevol`: 获取价量分布数据\n"
            "\n"
            "| 参数 | 必填 | 类型 | 说明 |\n"
            "|------|------|------|------|\n"
            "| stock_list | Y | List[str] | 股票代码列表 |\n"
        )
        methods = parse_skill_md(text)
        assert [m["name"] for m in methods] == ["get_pricevol"]

    def test_unnumbered_level3_heading(self):
        text = (
            "### 下载通达信数据文件 `download_file`\n"
            "\n"
            "```python\n"
            "tq.download_file(stock_code: str = '', down_type: int = 1)\n"
            "```\n"
            "\n"
            "下载通达信特定文件数据。\n"
        )
        methods = parse_skill_md(text)
        assert [m["name"] for m in methods] == ["download_file"]
        assert methods[0]["description"] == "下载通达信特定文件数据。"

    def test_unnumbered_heading_does_not_steal_previous_description(self):
        """上一节只有签名没有正文时, 不能把下一节的正文当成自己的描述。"""
        text = (
            "### 5.5 获取已订阅股票列表 `get_subscribe_hq_stock_list`\n"
            "\n"
            "```python\n"
            "tq.get_subscribe_hq_stock_list() -> List\n"
            "```\n"
            "\n"
            "---\n"
            "\n"
            "### 下载通达信数据文件 `download_file`\n"
            "\n"
            "下载通达信特定文件数据。\n"
        )
        methods = {m["name"]: m for m in parse_skill_md(text)}
        assert methods["get_subscribe_hq_stock_list"]["description"] == "获取已订阅股票列表"
        assert methods["download_file"]["description"] == "下载通达信特定文件数据。"

    def test_numbered_heading_not_parsed_twice(self):
        """带编号的标题只能被编号规则命中, 否则会报 duplicate method。"""
        text = (
            "### 2.1 获取K线行情 `get_market_data`\n"
            "\n"
            "获取 K 线。\n"
            "\n"
            "#### 批量获取 `get_market_snapshot_batch`\n"
            "\n"
            "批量快照。\n"
        )
        assert [m["name"] for m in parse_skill_md(text)] == [
            "get_market_data",
            "get_market_snapshot_batch",
        ]


class TestRealSkillCoversFormulaApi:
    """对着仓库里真实的 SKILL.md 校验公式接口的对外覆盖面。

    这几个方法曾经因为标题写法解析不到而从工具表里消失, 且没有任何测试
    发现 —— 只跑 --check 会得到「无漂移」, 因为 YAML 本来就是按漏掉的结果
    生成的。
    """

    @staticmethod
    def _specs() -> dict[str, dict]:
        from pathlib import Path

        skill = Path(__file__).resolve().parent.parent / "skills" / "SKILL.md"
        methods = parse_skill_md(skill.read_text(encoding="utf-8"))
        return {s["name"]: s for s in build_tool_specs(methods)}

    def test_all_formula_entrypoints_are_exposed(self):
        specs = self._specs()
        for name in (
            "formula_by_src",
            "formula_by_file",
            "formula_zb",
            "formula_xg",
            "formula_exp",
            "formula_process_mul_zb",
            "formula_process_mul_xg",
            "formula_process_mul_exp",
            "formula_get_all",
            "formula_get_info",
        ):
            assert name in specs, f"{name} 没有出现在对外工具表里"

    def test_formula_by_src_requires_src_and_stock_list(self):
        spec = self._specs()["formula_by_src"]
        params = {p["name"]: p for p in spec["params"]}
        assert params["formula_src"]["required"] is True
        assert params["formula_src"]["type"] == "str"
        assert params["stock_list"]["required"] is True
        assert params["stock_list"]["type"] == "List[str]"
        # 内部字段: tqcenter 收下了但不转发给 DLL, 不对外发布
        assert "domain" not in params
        assert "data_source" not in params

    def test_formula_tools_have_no_undocumented_params(self):
        """公式接口的每个参数都要有说明 —— 模型只能靠说明选参数。"""
        specs = self._specs()
        missing = [
            (name, p["name"])
            for name, spec in specs.items()
            if name.startswith("formula_")
            for p in spec["params"]
            if not p["description"]
        ]
        assert missing == []

    def test_other_recovered_methods_are_exposed(self):
        specs = self._specs()
        for name in ("get_pricevol", "get_match_stkinfo", "download_file"):
            assert name in specs
        assert specs["get_subscribe_hq_stock_list"]["description"] == "获取已订阅股票列表"


class TestEnumCoercion:
    """文档里的反引号取值要落到参数的真实类型上。

    生成字符串枚举会让数值参数两头都不可用: 传 int 被 pydantic 打回,
    传 "1" 被 tqcenter 的 type(value) is not int 判非法。列表参数上的
    「枚举」只是取值说明, 套上 Literal 会把 List[str] 整个换掉。
    """

    def test_int_enum_becomes_int_literal_values(self):
        from scripts.gen_tdx_quant_tools import coerce_enum
        assert coerce_enum("int", ["0", "1", "2"]) == [0, 1, 2]
        assert coerce_enum("int", ["0", "1231", "331"]) == [0, 331, 1231]

    def test_str_enum_passes_through(self):
        from scripts.gen_tdx_quant_tools import coerce_enum
        assert coerce_enum("str", ["none", "front", "back"]) == ["none", "front", "back"]

    def test_list_and_bool_never_get_enum(self):
        from scripts.gen_tdx_quant_tools import coerce_enum
        assert coerce_enum("List[str]", ["0", "1"]) is None
        assert coerce_enum("bool", ["0", "1"]) is None
        assert coerce_enum("Dict", ["0", "1"]) is None

    def test_non_numeric_values_on_int_drop_enum(self):
        from scripts.gen_tdx_quant_tools import coerce_enum
        assert coerce_enum("int", ["1d", "1w"]) is None

    def test_formula_count_is_not_a_closed_enum(self):
        """count 是区间语义 (大于 0 取最近 n 条), 不能变成 Literal。"""
        from pathlib import Path

        skill = Path(__file__).resolve().parent.parent / "skills" / "SKILL.md"
        specs = {s["name"]: s for s in build_tool_specs(
            parse_skill_md(skill.read_text(encoding="utf-8"))
        )}
        for name in ("formula_by_src", "formula_set_data_info"):
            params = {p["name"]: p for p in specs[name]["params"]}
            assert "enum" not in params["count"], f"{name}.count 不该有 enum"
            assert params["count"]["type"] == "int"
