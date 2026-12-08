# 04 · QClaw 期演进史（2026-04 ~ 2026-11）

> 本文记录 bilibili-knowledge-base（BKB）在 QClaw 时代的形成过程、关键决策与踩坑。
> 原始材料归档在 `~/.openclaw/files/archive/qclaw-2026/docs/work/`，本文件只保留"今天仍然成立"的部分。
> 学习本 skill 只需要看 `SKILL.md`；想理解"为什么长成现在这样"再看本文。

---

## 时间线

| 时间 | 事件 | 留下的东西 |
|---|---|---|
| 2026-04 | 起步：抓 B 站字幕，先走浏览器 CDP / 页面解析 | 结论：页面方案脆弱，最终全面走 API |
| 2026-08-21 | 拆成两个 skill：**BKB**（知识库/队列/订阅）与 **CP**（bilibili-content-processor，下载+字幕）。BKB 用 `--subtitle-only` 时通过 subprocess 调 CP，CP 零改动，靠 stdout 关键字判成败 | 拆分约定（已废弃，但见下方教训 1） |
| 2026-08-26 | 引入 `processing_type` 状态机：`none` / `download_only` / `subtitle_only` / `full`，目的是支持"先只下字幕、之后再补视频"的二次处理 | 状态机（现行） |
| 2026-08-27 | per-agent 配置 + 多存储目录需求（按任务类型指定不同 `data_root`） | `storage.*` 分类型目录（现行） |
| 2026-08-26~28 | 数据库审计（汇总与明细核对）；yt-dlp fallback（断点续传 + 412 退避） | `engine` 里的下载回退链（现行） |
| 2026-10-06 | **CP 从 Node.js 重写为 Python v1.0.0**：抽出 lib 层、统一 HTTP 重试、JSON 原子写、config schema 校验、去掉订阅逻辑、可被其他 skill 当库调用 | 今天的 `engine/` 结构 |
| 2026-10-10 | BKB 仍按 Node `process.js` 调 CP → CP 已是 `python -m bilibili_processor` → 字幕功能全挂，修 `call_content_processor` | 教训 1 的实证 |
| 2026-10-12 | 412 风控定论：必须走 `bilibili_api`（WBI 签名 + 浏览器伪装），裸打 `x/web-interface/*` 100% 412 | `SKILL.md` 的 412 章节（现行） |
| 2026-11-19 | **CP 整包并入 BKB**（`engine/`），CP 作为独立 skill 删除；SKILL.md 明确"不要调用外部 CP" | 今天的单 skill 形态（0.7.x） |

---

## 仍然有效的设计决策

1. **处理类型对用户可见、但不控制流程**。`processing_type` 只用于展示与二次处理判断；实际分支由命令参数决定（见 `SKILL.md`「处理类型状态机」）。
2. **已存在就跳过，三类产物规则一致**：视频、音频、字幕都有 existence check。全流程重跑不会重复下载/重复转写。
3. **CP 失败不自动转 Whisper**：由 agent 层询问用户后再走 Whisper，避免静默消耗 800 MB 依赖与长耗时。
4. **NULL 与空串语义必须区分**：`season_id` 为 `NULL` = 还没查过；为空串 = 查过但没有合集。否则每个视频每次运行都要多打一次详情接口。
5. **多存储目录**：`download_only` / `subtitle_only` / `full` 可各自指定目录；队列任务可覆盖输出路径。
6. **审计看"汇总 vs 明细"**：库内统计数与明细行必须对得上，不接受只报成功。

---

## 踩坑与教训（写下来以免重犯）

1. **跨 skill 的 subprocess 接口，一方重构就会静默断链**。
   CP 从 Node 改 Python 后，BKB 还在找 `process.js`，结果返回 `cp_not_found`，字幕功能整体失效且没有明显报错。
   → 结论：要么把接口契约写进双方 SKILL.md 并做回归，要么直接合并成一个 skill。**2026-11-19 选择了合并**。
2. **"代码里有引用"≠"建表时建了字段"**。
   `processing_type` / `subtitle_source` 代码在用，但 `videos` 建表漏建 → 状态无法持久化，状态机形同虚设。
   → 建表后必须做一次真实写入 + 读回验证，不能只跑 `--doctor`。
3. **skill 可移植化四原则**（本次改造反复用到）：
   不写死个人路径；依赖显式化（`requirements.txt`，不依赖 `pip -e` 装进宿主 site-packages）；
   相对路径基于 `$SKILL_DIR` 而不是 cwd；配置项单列 + `--doctor` 自检 + 写前备份。
4. **相对路径按 cwd 解析会在任意目录就地生成 `data/processed.db`**（实测过）。所以所有默认路径都必须由配置或 `$SKILL_DIR` 推导。

---

## 原始文档索引（归档，不在本 skill 内）

| 文档 | 内容 |
|---|---|
| `archive/qclaw-2026/docs/work/BKB-CP调用方式改造方案_20261010.md` | Node/Python 调用断链的根因与修法 |
| `archive/qclaw-2026/docs/work/bilibili-kb-processing-type优化方案_20260826.md` | 状态机与用户确认项 |
| `archive/qclaw-2026/docs/work/bilibili-knowledge-base-多存储目录需求方案_20260827.md` | 多目录需求与缺口 |
| `archive/qclaw-2026/docs/work/bilibili数据库审计记录_20260826.md` | 审计方法 |
| `archive/qclaw-2026/docs/work/bilibili-ytdlp-fallback集成_20260828.md` | 下载回退链 |
| `archive/qclaw-2026/docs/work/bilibili-kb-per-agent-config设计_20260827.md` | per-agent 配置 |
| `archive/qclaw-2026/docs/tech/bilibili-processor-python重构_20261006.md` | CP Python 化（engine 结构来源） |
| `archive/qclaw-2026/docs/tech/B站字幕整合方案-待优化事项_20260821.md` | 拆分期的 subprocess 方案 |
| `archive/qclaw-2026/docs/work/bilibili-content-processor迁移复用-方案-20261006.md` | 可移植化四原则的原始出处 |
