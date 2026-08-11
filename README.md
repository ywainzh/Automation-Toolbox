# ProxyScrape Auto-Registration

项目的 API 请求和 Turnstile 浏览器请求统一经过模块化代理池。代理池从文本
文件读取代理，按顺序轮换，并在代理失败时自动切换到下一条；代理池过期或
没有可用代理时会终止流程，绝不会静默回退到直连。

## 代理池配置

代理文件每行一条，支持带账号密码或无认证格式：

```text
http://username:password@host:port
host:port
```

在 `config.yaml` 中配置：

```yaml
proxy_pool:
  enabled: true
  file: "C:/path/to/proxies.txt"
  validity_days: 7
  created_at: ""
  expires_at: ""
  max_failures: 2
  cooldown_seconds: 60
```

有效期按以下优先级计算：

1. 填写 `expires_at` 时，以该 ISO-8601 时间为准；
2. 否则填写 `created_at` 时，以 `created_at + validity_days` 为准；
3. 两项都留空时，以代理文件最后修改时间加 7 天为准。

程序启动和每次取得代理前都会检查有效期。如果跨过截止时间，会显示
“代理池已过期”及具体截止时间，并要求更换代理文件。替换文件后保持
`created_at`/`expires_at` 为空，即可自动按新文件修改时间重新计算。

## 运行

```powershell
.\venv\Scripts\python.exe main.py
```

连续注册多个账号（每轮新建 API 会话，从邮箱池依次取用未用邮箱，
重复利用已开好的 Turnstile 浏览器）：

```powershell
.\venv\Scripts\python.exe main.py --count 3
```

单轮注册失败不会中断整体循环，会记录失败邮箱并继续下一轮，最后汇总
成功/失败次数。用 ``--email`` 指定邮箱时只适合单轮；多轮请使用邮箱池。

临时覆盖代理文件路径：

```powershell
.\venv\Scripts\python.exe main.py --proxy-file "C:\path\to\proxies.txt"
```

使用浏览器完成 Turnstile 时，紧随其后的注册请求会复用浏览器选中的
代理，以保持出口 IP 一致；其他请求继续从池中轮换。

Turnstile 验证默认由 DrissionPage 驱动的系统 Chrome 完成：自动穿透
Shadow DOM 定位并点击“我是人类”复选框，拿到 token 后直接返回，无需
人工介入；自动点击失败时可在弹出的 Chrome 窗口手动补点。注册页的旗帜、
统计和广告资源会通过 CDP 屏蔽，Turnstile 请求本身保持原样；组件加载
失败时会关闭当前浏览器并串行换代理。同一进程任何时刻只运行一个浏览器，
不会并发注册。

## Turnstile 方案

当前默认方案为 ``drission`` 引擎（``turnstile.browser.engine``）：

- 使用系统 Chrome（要求版本 ≥ 150，默认路径
  ``C:/Program Files/Google/Chrome/Application/chrome.exe``），保留原生
  指纹，不走无头模式；
- 自动点击复选框的逻辑移植自 Cloudflyer 项目（DrissionPage 穿透
  Shadow DOM 定位 iframe 内 checkbox）；
- 备选 ``playwright`` 引擎（``providers/turnstile/browser.py``）打开可见
  窗口等待人工验证，可用于自动点击失效时的兜底。

如需手动传入已验证的 token，使用 mock provider 并提供
``--turnstile-token``。

## 微软邮箱服务（邮箱池 + 验证码）

``email_verification.provider: microsoft`` 时对接微软邮箱开放接口
（``https://mail.0222999.xyz``），自动完成两件事：

1. **邮箱池**：启动时从 ``accounts`` 接口全量拉取邮箱（主邮箱 + 别名），
   落盘到 ``data/email_pool.json``（JSON，不入库）。注册成功后邮箱标记为
   ``used`` 并永久跳过；失败累计到阈值后标记 ``skipped``。下次运行从池里
   取未用邮箱，避免重复注册同一邮箱。
2. **验证码轮询**：注册后轮询 ``messages`` 接口（间隔
   ``poll_interval`` 秒），从邮件正文提取 ProxyScrape 验证码（10 位字母
   数字）。邮件发得慢时自动多查几次，直到超时（``timeout`` 秒）。

相关配置在 ``config.yaml`` 的 ``email_verification`` 段：

```yaml
email_verification:
  provider: microsoft          # mock | http | microsoft
  poll_interval: 5
  timeout: 180
  microsoft:
    base_url: https://mail.0222999.xyz
    api_key: "..."             # 开放接口 Key
    pool_file: data/email_pool.json
    fetch_on_start: true
    min_unused: 20
    max_failures: 2
```

邮箱池为空时流程会报错并提示配置 ``force_refresh: true`` 重新拉取，
不会静默回退到随机生成邮箱。用 ``--email`` 指定邮箱可绕过邮箱池。

## 导出

注册成功后，代理列表导出为原始 txt 格式（每行一条
``http://user:pass@ip:port``，与 ProxyScrape 官方导出一致），文件名用
邮箱前缀区分：

```
output/lennaohan60252_proxies_http.txt
```

只导出 txt，不再生成 JSON。

## 测试

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```
