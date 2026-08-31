# 本地结构化数据对账

[English](README.md)

按明确业务键对账两个本地 CSV、TSV 或 JSONL 导出文件，识别匹配、缺失、额外、重复及字段不一致记录。脚本不上传数据，也不修改源文件。

适用于数据迁移与实施、订单或付款核对、以及 QA 和数据工程版本比对；它不是通用表格分析器。

## 安装 Skill

需要受支持的 Agent 和当前版 [Skills CLI](https://github.com/vercel-labs/skills)。安装工具使用 Node.js；对账运行时只使用 Python 3.11+ 标准库。

```powershell
npx skills add 1184898069/local-data-reconciliation -g -a codex -y
```

随后对 Agent 说：`使用 $local-data-reconciliation 对账这两个导出文件。` Skill 会先提出键、字段、标准化规则、输出目录与资源上限，得到确认后才执行。

## 运行内置示例

在本仓库克隆目录中运行：

```powershell
python scripts/reconcile.py --spec tests/fixtures/basic/spec.json --output reconciliation-output
```

预期业务计数：左侧 5 行、右侧 4 行、匹配 1、字段差异 1、右侧缺失 1、右侧额外 1、左侧重复键 1。再次运行前请删除或更名 `reconciliation-output`；脚本绝不覆盖已有输出目录。

## 输出

- `report.json`：哈希、行数、比较列、完整业务计数、实际上限、资源耗时、截断和输入变更状态。
- `differences.jsonl`：顺序稳定且数量有界的差异明细；字段差异仅包含发生变化的规范化值。
- `failure.json`：已处理失败发生后唯一保留的产物。

重复键单独报告，不进入一对一字段比较。明细被截断时，汇总计数仍然完整。

## 上限与证据

默认保护上限为每侧 2 GiB、每侧 10,000,000 行、10 GiB SQLite 临时空间、100,000 条明细和 3,600 秒。它们是保护边界，不是已验证容量承诺。

发布门槛会运行每侧 1,000,000 行的可复现合成评测，并在 `docs/evaluations/` 记录用时、进程峰值内存、SQLite 峰值大小、精确计数和输入哈希不变结果。生产使用前应查看与机器相关的实测证据。

运行确定性测试：

```powershell
python -m unittest discover -s tests -v
```

## 安全与范围

输入始终以只读方式打开并留在本机。报告仅使用文件显示名，不记录完整输入路径；差异明细仍可能包含规范化值，应按源数据同等保护。详见 [SECURITY.md](SECURITY.md)。

首版不支持 XLSX、Parquet、在线数据库、云存储、模糊匹配、写回、图形界面、账户或收款。请先把数据导出为 CSV、TSV 或 JSONL。

完整 JSON 合同见 [references/spec-format.md](references/spec-format.md)。MIT 免费核心在支持范围内可独立完成任务。未来若提供付费服务，只包括人工确认范围、定制映射规则、证据报告、解释和一次有界复核；本仓库不收款。

## 许可证

[MIT](LICENSE)。欢迎通过 GitHub Issues 提交可复现问题，示例中不得包含敏感数据。

