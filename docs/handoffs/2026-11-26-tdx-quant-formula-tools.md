# TDX QUANT 公式接口补全（2026-11-26）

## 起因

对照 tqcenter 的公式 API 清单核对对外工具表，发现 `formula_by_src` / `formula_by_file`
两个最常用的入口**根本没有发布**，另有 6 个已写在 `skills/SKILL.md` 里的方法从未进入
`config/tools_tdx_quant.yaml`。

## 根因：codegen 的标题正则吃掉整节

`scripts/gen_tdx_quant_tools.py` 的两条标题规则各有一个洞：

1. 编号标题要求「编号 + 描述文字 + 反引号」：
   `^###\s+\d+\.\d+\s+(?P<title>[^`\n]+?)`…`
   `### 2.13 \`get_pricevol\`: …` 这种编号后直接跟反引号的写法，`+?` 至少要一个字符，
   整节解析失败被丢弃 —— 方法从工具表里消失。
2. 无编号标题只认 `####`，`### \`download_file\`` 匹配不到，整节被并进上一节
   （`get_subscribe_hq_stock_list`），于是后者拿到了前者的描述。

修复：编号标题的 title 改成 `*?`；无编号规则放宽到 `#{3,4}` 并加 `(?!\d+\.\d+\s)`
负向先行，避免同一条标题被两条规则各匹配一次（会报 duplicate method）。

`--check` 一直是绿的，因为 YAML 本来就是按「漏掉 6 个」的结果生成的 —— 漂移检测发现不了
源文档与解析器之间的缺口。现在补了对着真实 `skills/SKILL.md` 的覆盖测试。

## 发布面变化

- 工具总数 57 → **65**（网关合计 218 → **226**）
- 新增 8 个：
  - `formula_by_src`、`formula_by_file`（本次新写进 SKILL.md 9.11/9.12）
  - `formula_process_mul_exp`、`formula_get_all`、`formula_get_info`（此前被正则漏掉）
  - `get_pricevol`、`get_match_stkinfo`（同上）
  - `download_file`（同上；顺带修好 `get_subscribe_hq_stock_list` 的描述串味）
- 描述质量：`formula_zb` / `formula_xg` / `formula_set_data_info` / `download_file`
  的参数说明此前是空的（9.4 的参数说明写在了最后一个子标题下面，只落到 `formula_exp`），
  现已各自补齐；`formula_process_mul_zb` 的 `formula_name` 此前错写成「专家公式名称」
  （它读到了 9.8 的参数表），也已修正。

## 顺带修掉的一个 schema 坑：数值参数被塞字符串枚举

文档用反引号写取值，`extract_enum_from_description` 一律按字符串抓，于是：

- `formula_set_data(dividend_type=1)` → schema 是 `Literal['0','1','2']`，pydantic 直接
  打回 `Input should be '0'`；
- 照 schema 传 `"1"` → tqcenter 的 `type(value) is not int` 判非法，静默返回 `{}`；
- `send_warn(bs_flag_list=[...])` 的 `List[str]` 被 `Literal['0','1']` **整个替换**，
  传数组必然校验失败。

新增 `coerce_enum()`：`str` 参数保留字符串枚举；`int` 参数转成 int 枚举
（`[0,1,2]`、`[0,331,630,930,1231]`）；`List`/`Dict`/`bool` 上的「枚举」是取值说明，
直接丢弃。共修正 20 处，其中 17 处变成 int 枚举、3 处丢弃。

`count` 这类**区间语义**的数值参数不能变 Literal（`count=100` 是常态），
描述里不再用反引号包数字，改为「大于 0 取最近 n 条…」。

## 验证

- `python scripts/gen_tdx_quant_tools.py --check` → 65 methods，无漂移
- `pytest tests` → 2078 passed, 2 skipped
- `tests/test_gen_tdx_quant_tools.py` 新增 13 条：标题识别 4 条、真实 SKILL.md 覆盖 4 条、
  枚举归一 5 条（该文件共 40 条）
- 用 `build_tool_function` 生成 `formula_by_src` 的签名后，`TypeAdapter` 校验
  `count=100` / `dividend_type=1` / `formula_type=1` 全部通过

## 未做

- `formula_process_mul`（带 `formula_type` 的通用批量接口）没有发布：三个类型化包装
  （`_zb` / `_xg` / `_exp`）已覆盖，多一个同名不同义的入口只会让模型选错。
- 交易接口与 `print_to_tdx` 仍有 20 个参数描述为空（`order_type` / `price_type` 的取值
  只在正文里）。下单类参数没写清楚是实盘风险，建议单独一轮补。
- 网关需重启才会注册新工具（进程内工具表在启动时构建）。
