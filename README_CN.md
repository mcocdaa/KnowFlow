<div align="center">

# KnowFlow

支持动态 Key-Value 分面属性、多级分类目录与混合 AI 语义检索的知识库系统。

[![Family: *Flow](https://img.shields.io/badge/Family-*Flow-8A2BE2.svg)](https://github.com/mcocdaa)
[![CI](https://github.com/mcocdaa/KnowFlow/actions/workflows/ci.yml/badge.svg)](https://github.com/mcocdaa/KnowFlow/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/mcocdaa/KnowFlow?display_name=tag&sort=semver)](https://github.com/mcocdaa/KnowFlow/releases)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-blue.svg)](https://www.python.org/)
[![Docker Ready](https://img.shields.io/badge/Docker-Ready-blue.svg)](compose.yaml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[English](README.md) · [简体中文](README_CN.md)

<img src="docs/assets/demo_knowflow.gif" alt="KnowFlow Demo" width="840">

</div>

## ✨ 核心特性

- **三栏式知识工作台** — 集成分类目录树、分面筛选胶囊（Facet Filter Chips）与安全净化的 Markdown/代码/多媒体实时预览。
- **动态 Key-Value 属性模型** — 支持 `string`、`number`、`date`、`boolean`、`array` 等动态类型（如 `rating`、`tags` 及自定义分面属性），可按全局或分类维度绑定。
- **混合关键词与向量 AI 语义检索** — 结合高速关键词/分面过滤与 `/api/v1/ai/search` 语义检索（内置 `fastembed` `bge-small-zh-v1.5` 本地毫秒级向量检索，可选豆包大模型重排与自动打标签）。
- **热插拔插件扩展** — 支持运行时动态加载/卸载插件与路由扩展（内置 `rating` 星级评分、`knowflow_openclaw` 采集导入插件）。
- **Web 与 Electron 桌面端双栖支持** — 支持容器化 Web 部署（React 19 + FastAPI + MongoDB 7）及跨平台 Electron 桌面客户端打包。

## 🚀 快速开始

### 方式一：Docker Compose（推荐，一行命令启动）

```bash
git clone --recurse-submodules https://github.com/mcocdaa/KnowFlow.git
cd KnowFlow
cp .env.example .env && docker compose up -d --build
```

| 服务 | 访问地址 |
| :--- | :--- |
| **WebUI 前端** | `http://localhost:8002` |
| **Backend 健康检查** | `http://localhost:3002/api/v1/health` |

### 方式二：本地开发模式

环境要求：Python 3.11+、Node.js 22.12+、MongoDB 7（可通过 `docker run -d --name knowflow-mongo -p 27017:27017 mongo:7` 启动）：

```bash
cp .env.example .env
./scripts/start.sh local full
```

- **前端开发服务**：`http://localhost:5177`（自动代理 `/api` 至后端）
- **后端 API 服务**：`http://localhost:3000`

## 🤖 AI 与 API 接口

KnowFlow 提供标准 RESTful JSON 接口，便于自动化脚本、数据管道与 AI Agent 无头调用：

```bash
# 1. 创建携带动态 Key-Value 分面属性的知识项
curl -s -X POST http://localhost:3002/api/v1/item \
  -H "Content-Type: application/json" \
  -d '{
    "name": "RAG 架构设计笔记",
    "category": "AI 工程",
    "attributes": {
      "name": "RAG 架构设计笔记",
      "rating": 5,
      "tags": ["RAG", "VectorSearch"]
    }
  }'

# 2. 获取/查询知识项列表与分页检索
curl -s "http://localhost:3002/api/v1/item"
curl -s "http://localhost:3002/api/v1/item/search?q=RAG&sort=recent"

# 3. 混合 AI 语义检索
curl -s -X POST http://localhost:3002/api/v1/ai/search \
  -H "Content-Type: application/json" \
  -d '{
    "query": "检索增强生成与向量嵌入索引",
    "items": [
      {
        "id": "507f1f77bcf86cd799439011",
        "name": "RAG 架构设计笔记",
        "attributes": {"tags": ["RAG", "VectorSearch"], "rating": 5}
      }
    ]
  }'
```

> 注：单复数路由（`/api/v1/item`、`/api/v1/item/search`、`/api/v1/item/{id}` 与 `/api/v1/items`、`/api/v1/items/search`、`/api/v1/items/{id}`）均已同步挂载并完全兼容。

### 多来源原文检索

无头服务 `knowflow-kb` 可以把不同来源的原文建进同一个索引。资料按内容相关性召回，来源之间没有预设优先级。[示例清单](kb/eval_fixtures/mixed/sources.toml) 并列使用手册、工单、人工修订、对话和实验记录，全部为合成数据。原文可直接检索，摘要模型默认关闭。

| 输入资料 | 导入方式 | 可追溯信息 |
| --- | --- | --- |
| Markdown、TXT | `text_records`，设 `format = "text"` 并指定文件 | 来源标签、摘要、原文行范围和片段序号 |
| 工单、评审意见、实验记录等 JSONL 导出 | `text_records`，设 `format = "jsonl"`，显式选择文本字段 | 文件内物理行号，多字段片段标出各字段名 |
| Codex 对话导出 | `codex_jsonl`，合并重复的可见事件 | 发言角色、文件摘要、行范围和片段序号 |
| 其他系统 | 从已有的 `Document` JSONL 导入或提供独立的 `DocumentSource` 工厂 | 由适配器输出可回溯的原文与定位信息 |

在安装了 `kb/` 包的环境中，从仓库根目录运行下方示例。它只测试本地关键词检索，不下载模型或发布快照。

```bash
work="$(mktemp -d)"
fixtures=kb/eval_fixtures
knowflow-kb build --manifest "$fixtures/mixed/sources.toml" --incremental \
  --decontaminate-against "$fixtures/heldout_sample.jsonl" --output-root "$work/snapshots" \
  --kb-id mixed-isolated --embedder none --no-promote > "$work/build.json"
revision="$(python -c 'import json,sys; print(json.load(sys.stdin)["manifest"]["kb_revision"])' < "$work/build.json")"
cat "$fixtures/mixed/queries.jsonl" "$fixtures/codex_queries.jsonl" > "$work/queries.jsonl"
knowflow-kb eval --snapshot-root "$work/snapshots" --revision "$revision" \
  --embedder none --cases "$work/queries.jsonl"
```

清单中的每个 `[sources.名称]` 都声明一个工厂和输入文件列表。相对路径按清单所在目录解析。工厂选项均为字符串。单一来源也可直接用 `ingest --source … --input … --source-opt 键=值`。多个工厂的输出经过同一次脱敏、去重和留出集检查。结果报告列出每组读入和写入的数量。跨组条目 ID 冲突会阻止写入，不会静默覆盖旧文件。

可重复传入 `--manifest`，各清单分别解析相对路径，组名须唯一。需要中间文件时，`ingest --manifest … --output documents.jsonl` 可导出通用文档，再用 `build --input documents.jsonl` 构建。清单能加载 Python 工厂，只接受可信配置。

**按完整清单增量同步**。每轮提供要保留的所有来源和记录。更新文件即可修改内容，移除条目或从清单中移除输入即可撤回。清单仍指向缺失文件时构建失败，保留原版本。先在源端导出完整文件再原子替换，避免读取到半份数据。

- `--incremental` 校验 `CURRENT` 指向的快照。同库、同模型标识、同维度且索引文本相同时复用检索向量。模型权重、分词或池化方式变化时应更换模型标识或在独立快照根目录全量构建。
- 所有输入仍重新读取、脱敏、去重并按传入的留出集排查污染。稠密去污染可能额外计算向量。内容变化时重建完整 SQLite、全文索引和向量文件。`build.reused_vectors` 与 `build.embedded_vectors` 只统计检索索引。
- `build.no_change=true` 表示可跳过发布。否则先用 `--no-promote` 生成候选，核验原文与检索指标后再用 `knowflow-kb promote --snapshot-root "$work/snapshots" --revision "$revision"` 发布至本地快照目录。下一轮复用该目录。旧版本仍可回退，敏感资料撤权时还要处理留存副本。

例如，将已授权的修订记录导出成 JSONL 后，可在同一清单加入以下配置。只读取列出的标题、原说法、修订和原因。字段可以嵌套，各字段须是非空字符串，未选择的字段不参与文本或 ID 生成。

```toml
[sources.editorial]
source = "knowflow_kb.adapters.text_records"
input = ["edits.jsonl"]
[sources.editorial.options]
format = "jsonl"
source_label = "editorial"
kind = "review"
title_field = "topic"
text_fields = "before,after,review.reason"
domains = "writing,translation"
```

`text_records` 在脱敏后优先按段落和句子分块，每片最多 480 个字符。来源摘要基于所选文本和来源配置生成。相同输入在本地移动位置不改变条目 ID。若多行脱敏合并了原行，则用整份原文件的行范围标注。对照原文需要在受控环境保留来源标签、摘要与原始记录的映射。

#### 使用外部检索协议

配置 `KNOWFLOW_KB_ADAPTERS=knowflow_kb.adapters.dify`，并通过 `KNOWFLOW_KB_API_TOKEN_FILE` 指向非空令牌文件，或设置 `KNOWFLOW_KB_API_TOKEN`。缺少令牌时适配器会拒绝启动。服务实现 [Dify 外部知识库检索协议](https://docs.dify.ai/en/cloud/use-dify/knowledge/external-knowledge-api) 的只读子集，可独立部署。

向 `POST /retrieval` 发送 `Authorization: Bearer <token>`、`Content-Type: application/json` 和以下请求体。`knowledge_id` 使用构建时指定的 `--kb-id`。例如从上面的混合资料中查找蓝鹭剧场换票规则。

```json
{
  "knowledge_id": "mixed-isolated",
  "query": "蓝鹭剧场换票",
  "retrieval_setting": {"top_k": 3, "score_threshold": 0},
  "metadata_condition": {
    "logical_operator": "and",
    "conditions": [
      {"name": "kind", "comparison_operator": "in", "value": ["guide", "issue", "review"]}
    ]
  }
}
```

`top_k` 为 1 到 8 的整数。`score_threshold` 在 0 到 1 之间。省略 `metadata_condition` 可检索全部授权资料。只支持 `kind` 和 `domains`，每个维度最多一个条件。单个条件命中任一值即可，多个条件须同时满足。不支持的条件返回 422，错误令牌返回 401，未知知识库返回 404，快照不可用返回 503。

结果位于 `records` 列表中。每条包含 `title`、`score`、`content` 和 `metadata`。可直接用 `content` 对照脱敏后的手册、工单和答复修订。元数据仅含 `document_id`、`revision`、`source`、`kind`、`domains`。缺少安全定位时 `source` 为空。客户端在一次审阅中保留已返回的片段，后续在本地回读，并检查版本一致。历史意见可能相互矛盾，使用前应核对时间、适用条件和本次证据。

清单可加载 Python 工厂，仅使用可信配置。只在一个快照内合并同一批读者获准查看的资料。类别和领域仅作检索过滤。通用文档接口与外部检索共用读取令牌，若只允许外部调用方检索，应在入口仅放行 `POST /retrieval` 并阻止绕过入口直接访问服务。不同访问范围应分别部署快照并使用独立密钥。自动脱敏覆盖常见凭据、邮箱与用户目录，发布前仍须审查敏感信息和留出集污染。使用真实语料时换用对应的留出集与验证问题。

#### 对话导入与跨语言评估

`codex_jsonl` 可导入已授权的 Codex JSONL。默认按问答分段，折叠相邻重复事件，保留至少 40 个字符的可见对话。长回答拆分成可单独检索的片段。设置 `require_technical_signal = "true"` 可筛选具有技术信号的对话。导入器去除系统和开发者指令、推理事件、工具参数与工具输出正文，只摘录识别到的诊断信号。来源摘要取解压后统一换行为 LF 的 UTF-8 文件 SHA-256 前 16 个十六进制字符。可选的 `distill_url` 与 `distill_model` 会把脱敏片段交给指定服务生成检索提示，保留片段的原文与来源不变。

多语言检索须用同一嵌入模型构建、评估和服务。另用 `kb/eval_fixtures/codex_transfer.jsonl` 测跨语言改写和相近主题反例。分别评估自动提示（`score_threshold=0.55`，正阈值使用精确排序）和主动搜索（`score_threshold=0`，使用召回排序）。离线 `recall_at_1` 衡量首位排序，`threshold_sweep` 中的 `positive_relevant_at_1_rate` 则考虑提示阈值。首位结果仍可能低于阈值。发布与回退见[集群操作说明](deploy/k8s/knowflow-kb/README.md)。

## ⚙️ 配置与目录结构

### 环境变量（`.env`）

| 变量名 | 说明 | 默认值 |
| :--- | :--- | :--- |
| `FRONTEND_PORT` | Docker 前端主机映射端口 | `8002` |
| `BACKEND_PORT` | Docker 后端主机映射端口 | `3002` |
| `MONGODB_URL` | MongoDB 连接地址 | `mongodb://mongodb:27017` |
| `MONGODB_DB_NAME` | MongoDB 数据库名称 | `knowflow` |
| `DOUBAO_API_KEY` | 豆包大模型 API Key（可选，留空时自动使用本地 `fastembed` 向量推理） | *（空）* |

### 目录结构

```text
KnowFlow/
├── backend/          # FastAPI 后端（api/v1、managers、插件加载器、pytest 测试集）
├── frontend/         # React 19 + TypeScript + Vite + Ant Design 前端（Web 与 Electron）
├── kb/               # 独立解耦的无头不可变快照混合 RAG 服务（`knowflow_kb`）
├── deploy/           # Kubernetes 高可用 Kustomize 基础配置与存储覆盖层（`deploy/k8s/knowflow-kb/`）
├── plugins/          # 热插拔扩展插件目录（rating、knowflow_openclaw）
├── docker/           # 分层 Docker Compose 编排配置
├── compose.yaml      # 一键启动 Docker Compose 入口
├── scripts/          # 本地开发启停脚本（start.sh / stop.sh）
└── docs/             # 架构设计、API 文档与演示动图资源
```

### 测试与校验

```bash
cd backend && uv run --frozen pytest -q
cd frontend && npm run lint && npx vitest run && npm run build
ruff check kb/ && ruff format --check kb/ && pytest kb/tests -q
```

## 📄 开源协议

本项目基于 [MIT License](LICENSE) 开源。
