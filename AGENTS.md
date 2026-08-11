# 项目指导（AGENTS.md）

## Git 推送规范（必须遵守）

本仓库为 `github.com/ywainzh/ProxyScrape-Auto-Registration`，所有者账号为
**`ywainzh`**。推送必须使用环境变量 token，**禁止**触发 Git Credential
Manager（GCM）登录弹窗，**禁止**把 token 写入任何配置文件或远程 URL。

### 正确的推送方式（一次性 URL 内嵌 token）

```bash
git push "https://x-access-token:${GH_TOKEN_YWAINZH}@github.com/ywainzh/ProxyScrape-Auto-Registration.git" main
```

要点：

- 使用环境变量 **`GH_TOKEN_YWAINZH`**（属于 `ywainzh` 账号，与仓库所有者一致）。
- 认证格式必须是 **`x-access-token:`**，不能用 `bearer`（GitHub 推送端点
  会返回 `invalid credentials`）。
- token 只出现在单条命令内存中，**不落盘、不修改 `.git/config`、不写进
  远程 URL 配置**。推送后远程 URL 仍是干净的 HTTPS 地址。

### 禁止的做法

1. **不要用 `credential.helper = manager`**：系统级 Git 已配置 GCM，会弹
   "Connect to GitHub" 登录框。本仓库已通过
   `git config --local credential.helper ""` 禁用，保持禁用。
2. **不要用 `-c http.https://github.com/.extraheader=...`**：GitHub 对
   `bearer` 前缀返回 401，且该方式此前导致登录弹窗。
3. **不要提交 token 值**：`GH_TOKEN_YWAINZH` 等环境变量名可直接引用，
   token 值严禁打印、保存或提交。
4. **不要动全局 Git 配置**：不修改 `credential.helper`、不写入 token。

### 推送前检查

```bash
git status --short   # 确认要推送的内容
git remote -v        # 确认远程 URL 无 token 残留
```

### 敏感文件

- `config.yaml`、`data/`（含 `email_pool.json`）已被 `.gitignore` 排除，
  不会入库，内含真实密钥（Sub2API 管理员 key、微软邮箱 key）。
- `config.example.yaml` 是模板，所有密钥字段留空，可入库。
