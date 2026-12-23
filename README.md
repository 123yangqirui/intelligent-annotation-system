# 智能标注系统

Vue3 + TypeScript + FastAPI 的文本与图像标注工程。已加入身份权限、项目和标签规范、数据版本、人工标注、审核导出、模型插件与 API 配置、后台任务、PostgreSQL/MongoDB/Redis，以及资料采集客户端。已增加自然语言 Agent、Claude Agent SDK 接入、技能管理和可恢复工作流。

## 打开系统

[Web 工作空间](http://127.0.0.1:5173/) · [API 文档](http://127.0.0.1:8000/docs)

本机管理员用户名：`admin`。随机密码保存在 `.local/admin-password`；该目录已忽略，不提交到版本控制。

## 主动学习

已有环境先在 `backend` 执行 `uv run alembic upgrade head`，再重启 API、任务派发进程和 Celery 工作进程。使用最小间隔或最大熵时，文本模型服务也要更新到支持完整类别概率的版本。

1. 在项目「数据」页准备好 train、val、test 划分并发布版本。若计划按轮训练，先筛选 val 数据，完成标注和审核，再创建实验。
2. 在项目「主动学习」页新建实验，设置新增标注预算和每轮数量。没有现成模型时可先用随机采样。已有模型时，文本可选最低置信度、最小间隔或最大熵，图像可选最低置信度。
3. 从实验页领取本轮样本，标注并审核。全部通过后可提交累计训练，部署候选模型，用独立参考答案评估，再决定下一轮使用的模型。

详见[主动学习设计与验收](./docs/主动学习设计与验收.md)，包含预算、数据隔离、模型输出要求和实验对照方法。

## 启动

后端需要 uv 和 Python 3.12。前端使用 Node.js 22.22.2+（22 系列）、24.15.0+（24 系列）或 26+。

以下每个终端从仓库根目录开始。基础设施启动命令使用 macOS Homebrew；Windows 请先按 [Windows 本地开发](./docs/实现与运行说明.md#windows-本地开发) 准备数据库和队列。

终端 1：

```bash
cd backend
uv sync --locked
uv run python -m app.cli configure
uv run python ../scripts/local_infra.py start
uv run alembic upgrade head
uv run python -m app.cli seed-demo
uv run app/main.py
```

终端 2：

```bash
cd backend
uv run celery -A app.tasks.celery_app worker -Q annotation,training,deployment --pool=threads --concurrency=2 --loglevel=info
```

终端 3：

```bash
cd backend
uv run python -m app.cli dispatch
```

终端 4：

```bash
cd frontend
npm ci
npm run dev
```

终端 5，Agent Worker：

```bash
cd backend
uv run celery -A app.tasks.celery_app worker -Q agent --pool=threads --concurrency=2 --hostname=agent@%h --loglevel=info
```

Agent 配置、技能与测试边界见 [Agent 实现与使用说明](./docs/Agent实现与使用说明.md)。真实规划需要配置供应商凭证。

数据库与队列仅需启动一份。已有服务正在运行时不用重复启动。初始化、Docker、训练、备份和客户端见 [实现与运行说明](./docs/实现与运行说明.md)。

## 源码导航

- `backend/app/models.py`：业务表和关联。
- `backend/app/api.py`：接口、授权和事务用例。
- `backend/app/annotations.py`：标签、坐标和版本校验。
- `backend/app/tasks.py`：队列、执行、租约和恢复。
- `backend/app/inference.py`：模型调用、预算与缓存。
- `backend/app/agent/`：规划引擎、技能、业务工具与可恢复执行。
- `frontend/src/views/`：登录、项目、标注和管理员页面。
- `model_services/`：BERT/YOLO 服务与训练脚本。
- `client/`：Electron 资料采集客户端。
- `deploy/`：Docker Compose、Nginx 和镜像。

## 验证

```bash
cd backend
uv run python ../scripts/check.py
```

本机 PostgreSQL 已运行时，可以追加 `--postgres`。该选项会建表和删表，请为它准备单独的空库 `annotation_test`。检查日志保存在 `.local/verification/`。

### 2026-12-22 Windows 核验

- 后端 107 项测试在 SQLite 和独立 PostgreSQL 17 测试库中分别通过。最终 SQLite 回归测得后端代码行覆盖率约 83%。空库执行全部六次迁移后，`alembic check` 未发现模型与数据库结构差异。
- 隔离联调使用 FastAPI 测试客户端、PostgreSQL、两个 Redis 实例、Celery Worker 和 MongoDB。CSV 导入任务完成，写入 2 条文本和 6 条事件，待投递事件归零。
- 前端 26 项测试覆盖项目分区加载、翻页、文本草稿自动保存、导出状态更新等场景。采集客户端 12 项测试覆盖正文解析、图片字节保留、上传和会话管理等场景。
- 前端类型检查和生产构建、客户端语法检查、Python 与 Compose 静态检查通过。前端和客户端的 `npm audit` 在本次检查中均报告 0 项已知漏洞。
- 真实大模型调用、模型准确率、Docker/GPU 训练部署、浏览器和 Electron 窗口交互未在本轮验收。此前的浏览器、备份恢复等记录见 [全模块运行验收报告](./docs/全模块运行验收与问题修复报告.md)。

## 设计文档

- [整个项目的零基础代码导读](./docs/整个项目的零基础代码导读.md)
- [前端布局优化说明](./docs/前端布局优化说明.md)
- [实现与运行说明](./docs/实现与运行说明.md)
- [Agent 实现与使用说明](./docs/Agent实现与使用说明.md)
- [全模块运行验收与问题修复报告](./docs/全模块运行验收与问题修复报告.md)
- [优化与模块测试报告](./docs/优化与模块测试报告.md)
- [详细设计与实现方案](./docs/智能标注系统详细设计与实现方案.md)
- [零基础开发路线](./docs/零基础逐模块开发路线.md)
- [概要工程设计](./docs/智能标注系统工程设计.md)
