# Agri-Agent

> **分支说明**
> - `main`（本分支）：带全站水印版，默认注入 AGPL 水印
> - [`no-watermark`](https://github.com/GrayOcean0133/Agri-Agent/tree/no-watermark)：**去水印 GUI 版**，页面默认不注入水印
>
> 两条分支功能代码相同，仅水印默认行为不同；AGPL-3.0 许可证与版权声明对两个版本均有效。

插件化农业监护 Agent：探针组网 → 上线配对 → 心跳报警 → 定长日志 → 定时轮训 → 可视化 + LLM 对话。

内核只有五步骨架（请求 → 解析 → 校验 → 回填 → 停止），其余全是插件；换模型、加工具、换界面都不用改内核。

## 特性

- **探针即身份**：`(mac, ip)` 组网，UDP 单行 JSON 报文，7 台模拟探针（4 土培 / 2 水培 / 1 气象）
- **上线就配对**：中心发 `probe_inquiry`，探针回 `作物 + Hash`（没配过对回 `null`），中心发 `probe_bind`
  · 一致 → 沿用原表；`null` 或对不上 → 签发新 Hash 并**开新表**
- **两种心跳**：在线心跳（60s，只证明活着，超 30 分钟界面报警）与作物心跳（120s，带读数）
- **定长日志**：单台探针每表最多 65535 条，按 `(probe_id, id)` 索引滚动裁剪；
  `65535 × 2 min ≈ 91 天`，正好覆盖「近三个月」
- **定时轮训**：每日 00 / 06 / 12 / 18 点名、补配对、24h 窗口统计、归档 + 裁剪，产出一份可读 JSON
- **两个界面**：探针管理页（表格 + SVG 浓度图）与 TUI 风格 LLM 控制台，同页共存
- **判据来自数据**：土培六级制 + 水培 Yoshida 配方，阈值不写在代码里

## 快速开始

```bash
python -m pip install -r requirements.txt
cp .env.example .env            # 填 DEEPSEEK_API_KEY 等（OpenAI 兼容接口）
```

开三个终端：

```bash
# 1) 探针侧应答端：每台探针一个端口 9201-9207
python tools/probe_sim.py serve

# 2) Agent 界面：GUI + UDP 9100 在线感知
python -m agent ui              # http://127.0.0.1:8765

# 3) 让探针上线并持续上报（20s 一轮，约 100 分钟）
python tools/probe_sim.py run --scenario join     --collector 127.0.0.1:9100
python tools/probe_sim.py run --scenario steady --ticks 300 --interval 20 --collector 127.0.0.1:9100
```

打开 <http://127.0.0.1:8765/probes>：表格里 7 台在线、6 台自动配对拿到 Hash，点某一行右侧出 SVG 浓度图，
下方常驻控制台可以直接问「谁掉线了」「最近 24h 有效磷趋势」「跑一次轮训」。

## 架构

```
                     ┌────────────── 界面层（UIPlugin + Page）──────────────┐
  python -m agent ui │ /            终端对话      /chat        LLM 整页窗口   │
                     │ /probes      探针管理 + 浓度图 + 内嵌控制台            │
                     │ /nutrients   土培/水培养分视图                        │
                     └───────────────────────┬────────────────────────────┘
                                             │ Kernel.run_turn()
                     ┌───────────────────────▼────────────────────────────┐
  agent/             │ kernel 五步骨架 · protocol 文本工具协议 · registry 注册表 │
  只依赖 contracts    │ prompts 人设渲染 · cli 命令行                          │
                     └───────────────────────┬────────────────────────────┘
                                             │ 六类扩展点
   ┌─────────┬─────────┬──────────┬─────────┼─────────┬─────────┐
 Provider   Memory   Middleware   Tool       UI        Page
 (openai)  (滑动窗口) (注入/边界)  (26 个)    (http)    (插件页面)
                                             │
   plugins/ ─────────────────────────────────┘
   p0 提示词注入 · p1 记忆 · p2 JSON 解包 · p3 养分可视化
   p4 作物/建库 · p5 探针感知+界面 · p6 配对+日志表 · p7 轮训+图表 · p8 LLM 窗口

   data/  判据与样本     tools/  数据生成器 + 探针模拟器     prompts/  人设模板
```

数据流：

```
probe_sim ──probe_online / heartbeat / telemetry / probe_offline（UDP:9100）──▶ p5 状态机
                                                                              │ telemetry
                                                                              ▼
                                                        p6 找回配对表 → 插入 → 65535 滚动裁剪
配对：中心 probe_inquiry → 探针 probe_pair{crop, hash|null} → 中心 probe_bind{crop, hash, table}
模型：人设(作物 + 种植表 + 近三月表名 + 工具清单) → tool: 名字({json}) → 结论 + 依据
```

## 插件

| 插件 | 工具 | 页面 | 落点 |
| --- | --- | --- | --- |
| p0 系统提示词 | `inject_system_prompt` `list_system_prompts` `remove_system_prompt` | — | `.agent/state/system_prompt.json`，中间件拼进发给模型的副本 |
| p1 记忆 | `memory_write` `memory_get` `memory_search` `memory_delete` | — | `.agent/state/memory.json`，同 key 覆盖 |
| p2 JSON 解包 | `json_unpack` `json_get` | — | 摊平成 `readings.ph`、`issues[0].parameter` |
| p3 养分视图 | `nutrient_series` | `/nutrients` `/api/nutrients` | 12 项土培 / 12 元素水培，阈值取自基线 |
| p4 作物与库 | `crop_catalog` `crop_profile` `db_build` `db_query` | — | `data/agent.db`（crops/soil_params/hydro_elements/cases/meta） |
| p5 探针感知 | `probe_list` `probe_status` `probe_replay` | `/probes` `/api/probes` | UDP 9100 状态机 + 界面 + SVG 浓度图 |
| p6 配对与日志 | `pair_probe` `pair_scan` `pair_list` `pair_tables` `probe_logs` `probe_log_tail` `probe_window` `probe_maintenance` | `/api/pairing` | `records_<crop>_<hash6>`，单探针 65535 条滚动 + `archive_*` 归档 |
| p7 轮训与图表 | `patrol_now` `patrol_status` `patrol_report` | `/api/patrol` `/api/chart` | `.agent/state/patrol.json(l)`；图表序列 = 扁平三元组 |
| p8 LLM 窗口 | — | `/chat` `/api/llm/assets.js` | TUI 控制台；`data-mount` 内嵌，否则右下角浮窗 |

## 页面与接口

| 路径 | 说明 |
| --- | --- |
| `GET /` | 终端对话（TUI） |
| `GET /probes` | 探针管理：表格 + 详情 + SVG 浓度图 + 内嵌 LLM 控制台 |
| `GET /chat` | LLM 整页窗口 |
| `GET /nutrients` | 土培/水培养分条形图 |
| `GET /api/probes` · `POST /api/probes` | 探针快照 / clear·replay·inject·maintenance |
| `GET /api/pairing` · `POST /api/pairing` | 配对登记 / scan·pair |
| `GET /api/chart?probe_id=&hours=` | 浓度统计 + 走势（`series` 与 `metrics`） |
| `GET /api/patrol` · `POST /api/patrol` | 轮训状态 / 立即执行 |
| `POST /api/chat` | 一轮对话，返回 events / steps / final / stopped_by |

## 数据

| 文件 | 内容 |
| --- | --- |
| `data/rice_baseline.json` | 土培六级制 + 水培 Yoshida 1976 基线（判据唯一来源） |
| `data/rice_samples.json` | 14 条手写样本（9 土培 + 5 水培） |
| `data/generated/soil_cases.json` | `tools/gen_soil_cases.py` 生成的 200 条（input + label） |
| `data/crops/crop_catalog.json` | 6 种作物；rice 为 verified，其余标注 reference |
| `data/probes/network.json` | 组网：网段、网关、7 台探针的 mac/ip/端口/采集项 |

`data/agent.db`、`.agent/`、探针凭证与回放文件都是运行时产物，已 gitignore。

## 环境变量

| 变量 | 默认 | 作用 |
| --- | --- | --- |
| `AGENT_CROP` / `AGENT_DB` / `AGENT_HISTORY_DB` / `AGENT_TABLE` / `AGENT_MONTHS` | 水稻 / data/agent.db / 同左 / cases / 3 | 人设占位符 |
| `AGENT_PROBE_PORT` / `AGENT_PROBE_HOST` | 9100 / 127.0.0.1 | 在线感知监听 |
| `AGENT_PROBE_TTL` / `AGENT_PROBE_ALARM_MIN` | 180 / 1800 | 超时与报警阈值（秒） |
| `AGENT_PROBE_LOG_CAP` | 65535 | 单探针日志上限 |
| `AGENT_PATROL_HOURS` / `AGENT_PATROL` | 0,6,12,18 / on | 轮训时刻 / 开关 |
| `AGENT_PAIR_ENDPOINT` | 127.0.0.1:9201 | 组网里没写 responder 时的兜底地址 |

## 测试

```bash
python -m pip install -r requirements-dev.txt
pytest -q          # 95 个用例：内核 / 协议 / 插件 / 模拟器 / 配对 / 轮训 / 界面
ruff check .
```

用例全部不联网：模型接口用脚本化 FakeProvider，UDP 用进程内 socket，HTTP 用 `port=0` 的临时端口。

## 目录

```
agent/          内核（contracts / registry / kernel / protocol / prompts / cli）+ builtins + webui
plugins/        p0…p8 九个插件（工具、页面、中间件）
prompts/        人设模板 agri_expert.md
tools/          gen_soil_cases.py（样本生成器）· probe_sim.py（探针模拟器 + 配对应答端）
data/           判据基线、样本、作物清单、探针组网
tests/          95 个用例
```

## 许可证

本项目以 **GNU AGPL-3.0-or-later** 发布（见 [LICENSE](./LICENSE)），是少数带“网络条款”的严格 copyleft 协议：

- 修改、分发必须同样以 AGPL-3.0 开源，并保留版权声明；
- **把本项目的修改版部署成网络服务（SaaS）也视为分发**，必须向使用者提供完整源码；
- 不提供任何担保。

本分支所有页面默认斜向平铺 `AGRI-AGENT · AGPL-3.0 · © 2026 GrayOcean0133` 水印（HTTP 层统一注入，
设置 `AGENT_WATERMARK=off` 可关闭）。如需默认无水印的 GUI，请使用
[`no-watermark`](https://github.com/GrayOcean0133/Agri-Agent/tree/no-watermark) 分支；
该分支默认不注入水印，设置 `AGENT_WATERMARK=on` 可重新开启。如需闭源商用，请另行取得书面授权。
