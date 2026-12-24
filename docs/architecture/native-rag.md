---
title: 原生 RAG 与外部检索架构
version: 1.0
keywords: [RAG, 检索, Dify, 向量索引]
description: 原生切片混合检索与外部检索接口设计
---

# 原生 RAG 与外部检索架构

> Status: active | Authority: mixed (Part I user-approved; Part II ai-derived)

本文档定义 KnowFlow 原生切片混合检索能力，以及对外提供的标准外部检索接口（Dify External Knowledge API）。设计遵循由外向内原则：先锁定跨系统只读协议与授权边界，再复用 KnowFlow 既有异步钩子、路由自动加载与 MongoDB 数据模型构建内部单路径实现。

---

## Part I: User Design

*用户设计（持久锚点，`Authority: user-approved`）。*

- **改动范围（独立服务边界）**：本文档范围严格限定在 **KnowFlow 自身**（独立知识平台 / 独立数据源），不修改任何外部消费方，也不改动其他独立检索后端（如专用 PostgreSQL + pgvector 检索服务）。
- **原生产品能力**：KnowFlow 作为独立的知识管理平台，自身具备完整的原生 RAG 检索能力，覆盖知识项正文及上传文件全文切片，而非仅在调用方传入的少量元数据上做标题匹配。
- **接口与实现解耦**：KnowFlow 作为可插拔的标准知识数据源之一，对外仅暴露通用的标准只读检索协议（Dify External Knowledge API `POST /retrieval`），与任何外部消费方或其他检索后端保持同构可替换、彼此零源码与运行态耦合。
- **插件化与多样化**：KnowFlow 本身是插件化、多样化的平台——RAG 索引/向量/重排后端以及对外检索发布能力都应遵循 KnowFlow 原生的插件与动态 Key-Value 机制（通过 `plugins/` 与可插拔协议按需启用、扩展与替换），而非硬编码为单一固定形态。

---

## Part II: AI-Derived Implementation

*AI 技术设计（派生实现，`Authority: ai-derived`，可替换）。*

以下设计服务于上述用户设计，属于可按演进需要替换的派生实现层。

```mermaid
flowchart LR
    UI["Web / Desktop UI"] --> AI["POST /api/v1/ai/search"]
    EXT["External Agent / Dify Caller"] --> RET["POST /api/v1/retrieval"]

    AI --> SVC["RAGManager (Single Retrieval Core)"]
    RET --> AUTH["Read-only Token & Scope Gate"] --> SVC

    SVC --> LEX["Lexical Recall (Keyword / Metadata)"]
    SVC --> VEC["VectorIndex Protocol"]
    VEC --> EMB["Embedder Protocol (fastembed default)"]
    SVC --> RR["Reranker Protocol (Optional)"]

    HOOK["Item Hooks (Create / Update / Delete)"] --> PIPE["Extractor & Chunker"]
    PIPE --> HASH["Content SHA-256 Reuse"]
    HASH --> CHUNKS["MongoDB rag_chunks"]
    CHUNKS --> LEX
    CHUNKS --> VEC
```

### 1. 外部协议边界（由外向内）

#### 1.1 路由与挂载

对外只读检索入口挂载在 `backend/api/v1/retrieval.py`，经现有 `core/router_loader.py` 自动暴露为 `POST /api/v1/retrieval`；发布范围与领域过滤元数据由原生插件 `plugins/rag_retrieval/`（`rag_visibility`、`rag_domains` 动态 Key 与 `/api/v1/plugins/rag_retrieval/*` 接口）管理，可按 `plugins.yaml` 独立启停。外部调用方配置 `base_url = http://<host>:<port>/api/v1` 即可直接按标准 `{base_url}/retrieval` 路径调用，无需额外代理层或私有 SDK。

#### 1.2 鉴权与错误语义

- **独立只读凭证**：外部检索接口使用独立 Bearer Token，采用常量时间比对（`hmac.compare_digest`），与 WebUI 的写管理入口完全隔离。未配置凭证时默认关闭外部检索接口。
- **标准错误码**：

| HTTP 状态码 | 触发条件 |
| :---: | :--- |
| `401` | 缺失或无效的 `Authorization: Bearer <token>` |
| `404` | 请求的 `knowledge_id` 不存在或未对外发布 |
| `422` | 非法 JSON、`query` 或 `knowledge_id` 为空、`top_k` 超出 `[1, 8]`、`score_threshold` 超出 `[0, 1]`、不支持的 `metadata_condition` |
| `503` | 检索索引或底层数据库暂不可用 |

#### 1.3 请求与响应契约

请求体遵循 Dify External Knowledge API 子集：

```json
{
  "knowledge_id": "engineering-handbook",
  "query": "如何处理异步任务的超时重试",
  "retrieval_setting": {
    "top_k": 3,
    "score_threshold": 0.55
  },
  "metadata_condition": {
    "logical_operator": "and",
    "conditions": [
      {"name": "kind", "comparison_operator": "in", "value": ["markdown", "pdf"]},
      {"name": "domains", "comparison_operator": "in", "value": ["backend"]}
    ]
  }
}
```

- `top_k` 为 `[1, 8]` 整数（默认 `3`），`score_threshold` 为 `[0, 1]` 有限浮点数（默认 `0.0`）。
- `metadata_condition` 为可选对象，仅支持 `logical_operator: "and"`；每维最多一个 `in` 条件，限定在 `kind`（文档/文件类型）与 `domains`（领域标签）。任何越界字段或操作符直接返回 `422`。

响应体仅投影稳定字段，严禁透传任意私有动态属性或内部对象：

```json
{
  "records": [
    {
      "title": "异步任务规范",
      "content": "超时重试必须具备幂等键与指数退避上限。",
      "score": 0.84,
      "metadata": {
        "document_id": "66f1c2...",
        "revision": "sha256:9ab1...",
        "source": "docs/async-retry.md",
        "kind": "markdown",
        "domains": ["backend"]
      }
    }
  ]
}
```

- `content` 为命中的原始切片正文。
- `score` 归一化至 `[0, 1]` 并过滤低于 `score_threshold` 的条目。
- `revision` 反映该条知识项的内容版本哈希，便于调用方核验切片一致性。
- 空命中返回 `200 {"records": []}`。

#### 1.4 授权范围隔离（默认拒绝）

外部检索实行**默认拒绝（Default Deny）**：仅显式纳入已发布集合的分类（包含其子分类）及其标记为对外可见的知识项（例如依托 KnowFlow 既有动态 Key / 插件注册 Key 机制标记发布范围与可见性）可通过 `POST /api/v1/retrieval` 被查询。未发布的私有分类、草稿或敏感知识项在范围预过滤阶段即被排除，不进入向量打分或词法召回。

---

### 2. 原生索引与切片流水线

#### 2.1 生命周期集成

复用 `backend/core/hooks.py` 中已由 `ItemManager` 触发的三个核心钩子，驱动增量索引维护，避免在 CRUD 业务逻辑中硬编码 RAG 细节：

- `ITEM_CREATE_AFTER`：触发异步抽取、切片与向量写入。
- `ITEM_UPDATE_AFTER`：比对切片内容指纹，仅重算新增或变更切片，删除失效切片。
- `ITEM_DELETE_AFTER`：级联清理该 `item_id` 对应的全部 `rag_chunks`。

#### 2.2 文本抽取、切片与内容指纹复用

- **文本抽取器**：按知识项 `file_type` 与字段内容统一提取纯文本及章节标题，优先支持 Markdown、纯文本、源代码、JSON/YAML 与 PDF；无外部文件时回退至 `name`、`summary`、`content_text` 及白名单文本属性。
- **结构化切片**：Markdown 与文档按标题层级切分并保留路径上下文，长段按窗口大小与重叠度切分，每片携带 `chunk_index`、`heading_path` 与来源定位（如文件名与页码/标题锚点）。
- **幂等复用**：为每片计算 `content_sha256 = sha256(normalized_chunk_text)`，以 `(item_id, content_sha256)` 为复用键。知识项仅修改评分、标签或标题但正文未变时，直接跳过向量推理，只更新轻量元信息。

#### 2.3 存储模型与可插拔协议

MongoDB 新增 `rag_chunks` 集合保存切片事实源：

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `item_id` | `ObjectId` | 关联 `items._id` |
| `category_name` | `string` | 用于发布集合范围预过滤 |
| `chunk_index` | `int` | 切片在文档内的顺序 |
| `heading_path` | `string` | 章节路径，用于展示与上下文拼接 |
| `title` / `source` | `string` | 知识项标题与安全来源定位 |
| `kind` | `string` | 文档类型（如 `markdown`、`pdf`） |
| `domains` | `string[]` | 映射后的领域标签 |
| `text` | `string` | 切片正文 |
| `content_sha256` | `string` | 切片内容指纹 |
| `item_revision` | `string` | 文档级版本摘要 |
| `embedding` | `float[]` | 向量表示（由当前 `Embedder` 模型生成） |
| `embedding_model` | `string` | 生成向量的模型标识，防混用 |
| `updated_at` | `datetime` | 最近索引时间 |

底层计算与索引通过三个窄 `typing.Protocol` 解耦：

- `Embedder`：将文本批量编码为归一化向量。默认复用仓库现有依赖 `fastembed`（`BAAI/bge-small-zh-v1.5`），保证零外部服务依赖即可在 Docker Compose 与 Electron 桌面端开箱运行。
- `VectorIndex`：执行范围过滤后的近邻检索。默认提供基于进程内 NumPy 矩阵的轻索引（随 `rag_chunks` 增量同步），规模增长后可替换为外部向量存储后端，上层逻辑零改动。
- `Reranker`：可选精排协议，默认透传融合分数；按需接入云端或本地重排模型。

---

### 3. 统一检索内核（对内对外单路径）

新增单一服务层模块 `backend/managers/rag_manager.py`（提供 `RAGManager`），收拢全部召回与排序逻辑：

1. **范围与元数据预过滤**：先按调用方可见分类子树、`kind`、`domains` 收缩候选切片集。
2. **双路混合召回**：词法匹配（正则/分词匹配标题、路径与正文）与向量余弦相似度召回并行执行。
3. **融合与归一化**：采用 Reciprocal Rank Fusion（RRF）或加权融合合并候选，经可选 `Reranker` 精排后归一化至 `[0, 1]` 并截断至 `top_k`。

对内与对外入口共享同一检索内核：

- **对内入口（`POST /api/v1/ai/search`）**：未传 `items` 时由 `RAGManager` 直接检索全库切片并按知识项聚合返回命中摘要与来源片段（传入 `items` 时保持兼容模式），取代前端仅传有限条目列表且不含文件正文的搜索模式。
- **对外入口（`POST /api/v1/retrieval`）**：仅承担只读鉴权、集合到分类子树的映射、Dify 参数校验及最小字段投影，直接调用同一 `RAGManager`。

---

### 4. 分期落地与验收标准

| 阶段 | 交付范围 | 验收标准 |
| :--- | :--- | :--- |
| **Phase 1：原生切片 RAG** | 抽取器、结构化切片、`rag_chunks` 集合、`ItemManager` 钩子联动、`RAGManager` 混合检索、升级 `POST /api/v1/ai/search` | 上传长文档后可按正文段落召回并定位章节；修改非正文属性不重复计算 embedding；删除知识项后 `rag_chunks` 零残留 |
| **Phase 2：标准外部检索接口** | `backend/api/v1/retrieval.py`、独立只读 Bearer Token、分类发布范围控制与契约测试 | 未授权返回 `401`、未知集合返回 `404`、非法条件返回 `422`；未发布分类零泄漏；标准 Dify `POST /retrieval` 客户端零适配直接接入 |
| **Phase 3：可扩展后端（按需）** | 外部 Embedding / Rerank 适配器与可插拔外部向量索引实现 | 通过环境变量或配置切换底层后端，外部调用协议与内部调用方均无需改动 |

---

### 5. 默认起步实现选型（可替换）

基于上述用户设计，第一期采用零额外运维负担的默认实现，所有选型均封装在插件与窄协议边界内，后续可随时替换而不影响外部协议与核心 CRUD：

1. **集合（`knowledge_id`）与发布范围**：按 KnowFlow 原生**分类子树**结合**动态/插件注册 Key**（如可见性与归属集合标签）映射，默认拒绝未显式发布的分类与知识项。
2. **外部只读 Token 作用域**：仅属于 KnowFlow 自身 `POST /api/v1/retrieval` 入站接口的只读凭证，用于防止未授权调用方读取已发布知识，与 WebUI 管理写接口及其他独立知识服务完全隔离；默认沿用 `backend/config/settings.py` 现有 `read_secret()`（环境变量 / Secret 文件）零明文注入，按需可扩展为网页密钥管理插件。
3. **向量索引起步形态**：默认复用已有 `fastembed`（`BAAI/bge-small-zh-v1.5`）+ MongoDB `rag_chunks` 持久化 + 进程内 NumPy `VectorIndex`（零新增运维组件，兼容 Docker Compose 与 Electron 桌面端）；通过 `Embedder` / `VectorIndex` / `Reranker` 协议保持随时可插拔替换为外部向量库或云端模型服务。
