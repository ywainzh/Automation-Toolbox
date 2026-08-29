# Automation Console（ProxyScrape + Bitdeer 统一控制台）

本仓库以原 ProxyScrape Auto-Registration 为统一单仓，集成了 `bitdeer-auto-res`，
首批包含两个可独立运行的自动化任务和一个本地 Web 控制台：

- `apps/proxyscrape/`：ProxyScrape 自动注册任务。
- `apps/bitdeer/`：Bitdeer 自动注册任务（每轮通过设置页配置的 Cloud Mail 新建邮箱）。
- `web/`：本地 FastAPI 控制台，提供 Bitdeer、ProxyScrape、Settings 三个页面。
- `shared/`：两个任务重复使用的公共模块。
- `tools/`：统一配置、迁移、脱敏等工具。

## 快速开始

### 1. 安装依赖

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
```

任务需要的浏览器/代理/人工验证工具按实际配置准备；第一版 Web 控制台默认只绑定本机。

### 2. 准备统一配置

如果已有一套旧 `config.yaml`：

```powershell
.\venv\Scripts\python.exe tools\migrate_config.py `
  --proxy "C:\path\to\old-proxyscrape\config.yaml" `
  --bitdeer "C:\path\to\bitdeer-auto-res\config.yaml" `
  --output config.yaml
```

如果是从零开始：

```powershell
Copy-Item config.example.yaml config.yaml
# 然后编辑 config.yaml
```

`config.yaml` 是本地真实配置，已加入 `.gitignore`，不会入库。密钥字段不要提交到代码、日志、SQLite 或 Git 历史。

### 3. 启动 Web 控制台

```powershell
.\venv\Scripts\python.exe run_web.py
```

浏览器打开：

- 首页：`http://127.0.0.1:8000/`
- Bitdeer 任务页：`http://127.0.0.1:8000/tasks/bitdeer`
- ProxyScrape 任务页：`http://127.0.0.1:8000/tasks/proxyscrape`
- Settings：`http://127.0.0.1:8000/settings`

Web 不直接 import 两个旧任务的 `main.py` 后在线程里跑，而是通过 subprocess 启动对应任务 CLI，浏览器/验证码/代理状态与 Web 进程隔离。

### 4. 独立命令行运行

ProxyScrape：

```powershell
.\venv\Scripts\python.exe run_proxyscrape.py --count 1
.\venv\Scripts\python.exe run_proxyscrape.py --count 3 --email "your_email@example.com"
```

Bitdeer：

```powershell
.\venv\Scripts\python.exe run_bitdeer.py --count 1
.\venv\Scripts\python.exe run_bitdeer.py --count 5 --concurrency 2 --llm-concurrency 1
```

## 目录结构

```text
apps/
  proxyscrape/       ProxyScrape 任务目录（app.yaml + main.py + 注册流程模块）
  bitdeer/           Bitdeer 任务目录（app.yaml + main.py + 注册流程模块）
shared/              公共能力：ApiClient、代理池、Cloud Mail、Sub2API、日志等
web/                 FastAPI 应用、路由、模板、SQLite、任务调度
tools/               配置加载、旧配置迁移、脱敏/密钥保留工具
run_web.py           启动 Web 控制台
run_proxyscrape.py   启动 ProxyScrape 任务 CLI
run_bitdeer.py       启动 Bitdeer 任务 CLI
config.example.yaml  统一配置模板
requirements-web.txt Web 控制台额外依赖
```

### 新增一个任务页

在 `apps/<task_id>/` 下新增：

- `app.yaml`：任务 id、展示名、页面标题、入口命令、运行表单字段。
- `main.py`：标准任务入口，读取统一 nested config 后运行自己的注册流程。

`GET /api/apps` 会自动扫描 `apps/*/app.yaml`，未来新增任务不需要重构整站通用路由。

## 统一配置

配置模板见 `config.example.yaml`，主要分四块：

```yaml
server:
  host: 127.0.0.1
  port: 8000
  python: ""   # 可选；Web subprocess 使用哪个 Python

common:
  timeout: 60
  retries: 3
  proxy_pool: { ... }
  email_verification: { ... }
  sub2api: { ... }
  tasks:
    max_global_running: 3  # 全局最多同时运行几个自动化任务，可在设置页调整

apps:
  proxyscrape: { ... }
  bitdeer: { ... }
```

关键约定：

- `common.*` 放两个任务都可能用到的 HTTP、代理、邮箱、Sub2API、全局任务调度设置。
- `apps.proxyscrape.*` 放 ProxyScrape 专属配置。
- `apps.bitdeer.*` 放 Bitdeer 专属配置。
- 全局并发由 `common.tasks.max_global_running` 控制，也可在设置页「基础设置 → 同时运行任务数」改，保存后立即生效、无需重启。每个并发任务都会各起一个可见浏览器，机器扛不住就调小。两个 ProxyScrape 任务同时跑会争抢同一个邮箱池文件（`data/email_pool.json`），不同任务之间则互不影响。

## Web 任务历史与日志

任务历史写入本地 SQLite `data/web.db`，日志写入 `data/logs/jobs/<job_id>.log`。
Web 启动的每次任务使用独立产物目录 `data/artifacts/jobs/<job_id>/`，可在任务页和
运行历史页下载，不会与其他任务的输出混用。

主要接口：

- `GET /api/apps`：返回任务清单。
- `POST /api/tasks/{app_id}/run`：启动任务，返回 `job_id`。
- `GET /api/jobs`：查询任务历史。
- `GET /api/jobs/{job_id}`：任务状态和摘要。
- `GET /api/jobs/{job_id}/logs?offset=...`：增量读取日志，供前端轮询。
- `POST /api/jobs/{job_id}/cancel`：取消 running/waiting 任务。
- `POST /api/settings/test/{service}`：检测代理、LLM 或 Cloud Mail 连接。
- `GET /api/jobs/{job_id}/artifacts/download`：下载单次运行的账号产物。
- `GET /api/tasks/{app_id}/artifacts/download`：打包下载该任务的全部账号产物。

## Settings 页面

Settings 页面支持编辑并保存本地 `config.yaml`。这是仅绑定本机的管理页面，Sub2API、LLM 与 Cloud Mail 密钥会在输入框中明文显示和编辑；这些值不会写入任务表、日志或 SQLite。代理、LLM 与 Cloud Mail 分组可直接检测当前输入值，LLM 模型也可在页面中配置。

## ProxyScrape 代理池说明

代理池从文本文件读取代理，按顺序轮换；代理失败时自动切换下一条。代理文件每行一条：

```text
http://username:password@host:port
host:port
```

在 `config.yaml` 的 `common.proxy_pool` 中启用：

```yaml
common:
  proxy_pool:
    enabled: true
    file: "C:/path/to/proxies.txt"
    validity_days: 7
    created_at: ""
    expires_at: ""
    max_failures: 2
    cooldown_seconds: 60
```

有效期优先级：

1. `expires_at` 填写时以该 ISO-8601 时间为准；
2. 否则 `created_at` 填写时以 `created_at + validity_days` 为准；
3. 都为空时以代理文件最后修改时间加 7 天为准。

程序启动和每次取得代理前都会检查有效期。代理池过期时不会静默回退直连，会要求更换代理文件。

## ProxyScrape Turnstile 与邮箱验证

ProxyScrape 任务仍沿用原实现，Turnstile 默认通过可见 Chrome/DrissionPage 自动定位点击“我是人类”复选框；自动点击无效时可人工补点。

两个任务统一使用设置页配置的 Cloud Mail。每轮注册都会新建邮箱，并从同一服务轮询验证码；运行入口不读取微软邮箱或本地邮箱池。

## Bitdeer 任务

Bitdeer 任务通过 Cloud Mail 发码、浏览器字段填写和 LLM 识别，相关专属配置位于 `apps.bitdeer`。运行前需检查：

- `apps.bitdeer.browser.sign_up_url`
- `apps.bitdeer.browser.executable_path`
- `apps.bitdeer.llm.api_base` / `api_key`
- `apps.bitdeer.sub2api_account`
- `apps.bitdeer.defaults.count` / `concurrency` / `llm_concurrency`

## 测试

```powershell
.\venv\Scripts\python.exe -m pytest -q
```

当前覆盖：

- 配置迁移与 nested config 读写。
- 旧 ProxyScrape / Bitdeer 业务测试的导入路径迁移。
- Web 页面、API、任务创建、日志增量读取、取消任务、全局并发限制。
- 设置页结构、明文配置读取与保存。

## 敏感文件与 Git

以下内容不得入库：

- `config.yaml`
- `data/`
- `output/`
- 任何包含真实 token、邮箱密钥、Sub2API key 的文件

提交前建议检查：

```powershell
git status --short
git check-ignore -v config.yaml data data/web.db data/logs/jobs/ output
```

本仓库远程属主是 `ywainzh`；如需推送，遵守本仓库 `AGENTS.md`：
使用 `GH_TOKEN_YWAINZH`，禁止 GCM 登录弹窗，禁止把 token 写入配置或远程 URL。
