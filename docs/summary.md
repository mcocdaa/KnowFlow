# KnowFlow 项目总结

> Status: active | Authority: ai-derived

## 项目概述

**KnowFlow** 是一个知识管理系统，旨在帮助用户高效管理、检索和组织各类知识资源。系统采用前后端分离架构，支持文件导入、动态属性管理、插件扩展和 AI 语义检索等功能。

---

## 技术架构

### 前端技术栈

| 技术 | 版本 | 用途 |
|------|------|------|
| React | 19.2.0 | UI 框架 |
| TypeScript | 5.9.3 | 类型安全 |
| Vite | 7.3.1 | 构建工具 |
| Ant Design | 6.3.1 | UI 组件库 |
| Redux Toolkit | 2.11.2 | 状态管理 |
| Styled Components | 6.3.11 | CSS-in-JS 样式 |
| Vitest | 4.0.18 | 测试框架 |
| Electron | 40.7.0 | 桌面应用 |

### 后端技术栈

| 技术 | 版本 | 用途 |
|------|------|------|
| Python | 3.12+ | 运行环境 |
| FastAPI | - | Web 框架 |
| Uvicorn | - | ASGI 服务器 |
| MongoDB | 7 | 数据库 |
| pymongo | - | MongoDB 异步驱动（AsyncMongoClient） |

---

## 核心功能模块

### 1. 知识项管理

- **文件上传**: 支持拖拽上传、自动提取文件元数据
- **CRUD 操作**: 完整的创建、读取、更新、删除功能
- **动态属性**: 基于 Key-Value 系统的灵活属性管理
- **文件预览**: 支持图片、视频等媒体文件预览

### 2. Key-Value 系统

- **Key 定义**: 支持多种数据类型（string, number, boolean, array, object）
- **分类管理**: 层级分类结构，支持父子关系
- **内置 Key**: 预定义的基础属性、时间属性等
- **自定义 Key**: 用户可创建自定义属性

### 3. 搜索与检索

- **关键词搜索**: 支持按名称、路径等字段搜索
- **排序功能**: 按点击次数、星级、时间等排序
- **AI 语义检索**: 集成豆包 AI 进行语义理解检索

### 4. 插件系统

- **动态加载**: 运行时加载和卸载插件
- **标准化接口**: 统一的插件接口定义
- **插件类型**: 知识源导入、检索、知识处理、可视化、自动化
- **内置插件**: 星级评分插件

### 5. AI 集成

- **语义检索** (`POST /api/v1/ai/search`): 自然语言混合语义查询知识库（支持豆包 AI 与本地 `fastembed` 向量回退）
- **自动标签** (`POST /api/v1/ai/auto-tag`): 基于知识项内容与已有分类/Key 自动提取并推荐结构化标签（已上线）

---

## 系统架构图

```
┌─────────────────────────────────────────────────────────────┐
│                        前端应用                              │
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────┐         │
│  │   React     │  │   Redux     │  │ Ant Design  │         │
│  │   组件层    │  │  状态管理   │  │   UI 组件   │         │
│  └─────────────┘  └─────────────┘  └─────────────┘         │
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────┐         │
│  │   插件系统   │  │  API 服务   │  │  Electron   │         │
│  │  动态加载    │  │  HTTP 通信  │  │  桌面应用   │         │
│  └─────────────┘  └─────────────┘  └─────────────┘         │
└───────────────────────────┬─────────────────────────────────┘
                            │ HTTP/REST API
                            ▼
┌─────────────────────────────────────────────────────────────┐
│                        后端服务                              │
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────┐         │
│  │   FastAPI   │  │  路由层     │  │  业务逻辑   │         │
│  │  Web 框架   │  │  api/v1/    │  │  managers/  │         │
│  └─────────────┘  └─────────────┘  └─────────────┘         │
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────┐         │
│  │  插件加载器  │  │  Key 缓存   │  │  AI 集成    │         │
│  │ plugin_manager│  │  300s TTL   │  │  豆包 API   │         │
│  └─────────────┘  └─────────────┘  └─────────────┘         │
└───────────────────────────┬─────────────────────────────────┘
                            │ pymongo (异步驱动)
                            ▼
┌─────────────────────────────────────────────────────────────┐
│                       MongoDB 数据库                         │
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────┐         │
│  │   items     │  │ categories  │  │    keys     │         │
│  │  知识项     │  │   分类      │  │  Key 定义   │         │
│  └─────────────┘  └─────────────┘  └─────────────┘         │
└─────────────────────────────────────────────────────────────┘
```

---

## 数据模型

### 知识项 (items)

| 字段 | 类型 | 说明 |
|------|------|------|
| `_id` | ObjectId | 唯一标识 |
| `name` | string | 知识项名称 |
| `created_at` | datetime | 创建时间 |
| `updated_at` | datetime | 更新时间 |
| `file_path` | string | 文件路径 |
| `file_type` | string | 文件类型 |
| 动态属性 | various | Key-Value 系统 |

### 分类 (categories)

| 字段 | 类型 | 说明 |
|------|------|------|
| `_id` | ObjectId | 唯一标识 |
| `name` | string | 分类名称 |
| `title` | string | 显示标题 |
| `parent_name` | string | 父分类名称 |
| `is_builtin` | boolean | 是否内置 |

### Key 定义 (keys)

| 字段 | 类型 | 说明 |
|------|------|------|
| `_id` | ObjectId | 唯一标识 |
| `name` | string | Key 名称 |
| `title` | string | 显示标题 |
| `value_type` | string | 数据类型 |
| `category_name` | string | 所属分类 |
| `is_required` | boolean | 是否必填 |
| `is_visible` | boolean | 是否可见 |
| `plugin_name` | string | 所属插件 |

---

## API 接口概览

### 基础信息

- **Base URL**: `http://localhost:3000/api/v1`
- **CORS**: 已启用跨域支持

### 主要接口

| 模块 | 接口 | 方法 | 说明 |
|------|------|------|------|
| 健康检查 | `/health` | GET | 服务状态检查 |
| 知识项 | `/item`（别名 `/items`） | GET/POST | 列表/创建 |
| 知识项检索 | `/item/search`（别名 `/items/search`） | GET | 关键词/分面/分类分页检索 |
| 知识项详情 | `/item/{id}`（别名 `/items/{id}`） | GET/PUT/DELETE | 详情/更新/删除 |
| 文件上传 | `/upload` | POST | 文件上传 |
| 分类 | `/categories` | GET/POST | 列表/创建 |
| 分类 | `/categories/{id}` | GET/PUT/DELETE | 详情/更新/删除 |
| Key | `/keys` | GET/POST | 列表/创建 |
| Key | `/keys/{name}` | GET/PUT/DELETE | 详情/更新/删除 |
| 插件 | `/plugins/manifests` | GET | 插件清单 |
| 插件 | `/plugins/{name}/frontend` | GET | 插件前端代码 |
| AI 语义检索 | `/ai/search` | POST | 混合语义检索 |
| AI 自动标签 | `/ai/auto-tag` | POST | 自动生成推荐标签 |

---

## 部署方式

### 开发环境

```bash
# 后端
cd backend
pip install -r requirements.txt
python main.py

# 前端
cd frontend
npm install
npm run dev
```

### Docker 部署

```bash
cd backend
docker-compose up -d
```

### Electron 打包

```bash
cd frontend
npm run electron:build
```

---

## 项目特色

### 1. 异步架构

- 后端全异步实现（FastAPI + PyMongo AsyncMongoClient）
- 高并发处理能力
- 数据库连接重试机制

### 2. 动态属性系统

- Key-Value 灵活定义
- 数据类型自动转换
- 分类层级管理

### 3. 插件扩展

- 动态加载/卸载
- 前后端插件支持
- 标准化接口

### 4. AI 增强

- 语义检索能力（`POST /api/v1/ai/search`）
- 自动标签生成（`POST /api/v1/ai/auto-tag`）

### 5. 桌面应用

- Electron 跨平台支持
- 本地文件系统访问

---

## 目录结构

```
KnowFlow/
├── backend/                    # 后端代码
│   ├── main.py                 # 应用入口
│   ├── api/                    # API 路由
│   ├── managers/               # 业务逻辑
│   ├── core/                   # 核心模块
│   ├── config/                 # 配置
│   ├── utils/                  # 工具函数
│   ├── test/                   # 测试用例
│   └── data/                   # 数据目录
├── frontend/                   # 前端代码
│   ├── src/
│   │   ├── components/         # 组件
│   │   ├── store/              # Redux 状态
│   │   ├── hooks/              # 自定义 Hooks
│   │   ├── services/           # API 服务
│   │   ├── plugins/            # 插件系统
│   │   ├── theme/              # 主题配置
│   │   └── types/              # 类型定义
│   ├── electron/               # Electron 主进程
│   └── tests/                  # 测试用例
├── docs/                       # 文档目录
│   ├── backend/                # 后端文档
│   ├── frontend/               # 前端文档
│   ├── architecture.md         # 架构设计
│   ├── key-system-design.md    # Key 系统设计
│   └── plugin-system-design.md # 插件系统设计
└── plugins/                    # 插件目录
```

---

## 未来规划

1. **AI 增强**: 更智能的语义理解和自动分类
2. **协作功能**: 团队共享和权限管理
3. **插件市场**: 官方插件生态
4. **多语言支持**: 国际化
5. **移动端**: 响应式设计或原生应用
