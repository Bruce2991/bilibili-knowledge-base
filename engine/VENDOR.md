# VENDOR —— 内嵌的第三方引擎

本目录是 `bilibili-content-processor` 的**完整快照**，用于支撑 `bilibili-knowledge-base` 的字幕获取能力。

## 来源

| 项 | 值 |
|---|---|
| 原 skill | `bilibili-content-processor` v1.4.1 |
| 原路径 | `F:\openclaw-launcher\_internal\instance\openclaw\.openclaw\skills\bilibili-content-processor` |
| 搬运日期 | 2026-11-18 |
| 搬运方式 | 整包 `cp -r`，仅删除运行数据与本机配置 |

## 删除/改动了什么（均非代码）

```
data/            # 删除：运行时的 processed.db
logs/            # 删除：运行日志
.pytest_cache/   # 删除：测试缓存
config.yaml      # 删除：本机配置（含绝对路径），合并后由 KB 的 config.yaml 统一提供
__pycache__/     # 删除：字节码
SKILL.md         # 改名为 UPSTREAM-SKILL.md：内容不变，仅去掉"技能标记"文件名
```

改名 `SKILL.md` 的原因：OpenClaw 按 `SKILL.md` 发现技能，这个嵌套文件会让 `engine/`
被当成第二个 `bilibili-content-processor` 加载，触发技能优先级冲突（2026-11-18 已踩过同类坑）。

## 为什么保留 `src/` 这层结构

引擎内部使用相对导入（`from .api import ...`），且自带测试通过 `test_file.parent.parent / "src"` 定位源码。
保持 `engine/src/bilibili_processor/` 原样，才能做到**代码一行不改、48 个测试全绿**。
换成平铺结构就得改代码，违背"引擎零改动"的原则。

## 零改动证明

```bash
diff -r -x data -x logs -x .pytest_cache -x __pycache__ \
        -x config.yaml -x SKILL.md -x UPSTREAM-SKILL.md \
  "<原 CP 目录>" "<本目录>"
# 无输出 = 代码与测试完全一致（仅上面列出的运行数据与文档名不同）
```

## 验收命令

```bash
cd engine
python -m pytest tests/ -q      # 期望 48 passed
```

## 约束

1. **不要直接改本目录里的 `.py`**。需要改引擎行为时，在 `core/` 里包一层，或按执行方案的阶段 4 同步化时一并迁移。
2. 本目录内的 `config.example.yaml` 只作模板参考，运行时用的是 KB 根目录的 `config.yaml`。
3. `scripts/` 与 `requirements.txt` 保留是为了让 14 个 bootstrap/envcheck 测试继续通过；
   它们与 KB 的实际运行无关，计划在**阶段 5** 清理（届时这 14 个测试一并删除）。
4. 上游若发布新版本，按 CHANGELOG 对比后手工合并，不要覆盖式更新（会丢失本目录的约束说明）。
