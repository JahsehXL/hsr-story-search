# 管理后台与认证

| 运行方式 | 管理入口 | 身份校验 |
| --- | --- | --- |
| 本地启动器 | 浏览器右上角「管理」 | 启动器自动打开页面，以一次性令牌建立会话 |
| 独立自托管 | 服务端管理 API | `HSR_ADMIN_AUTH=code`，配置见 [Docker 自托管](build-guide.md#docker-自托管) |
| 统一后台 | 主站 `/admin/` | Cloudflare Access 准入，星轨后端再次校验令牌 |

服务器版首页只提供检索界面。`HSR_ACCESS_CODE` 控制读者访问，留空时公开只读。管理员凭据另行配置。

## 统一后台

[环境变量示例](../.env.example) 使用 Cloudflare 模式。设置以下参数，`HSR_PUBLIC_PREFIX` 与实际访问路径保持一致，首尾都要有斜杠。

```dotenv
HSR_ADMIN_AUTH=cloudflare
HSR_CF_TEAM_DOMAIN=https://your-team.cloudflareaccess.com
HSR_CF_AUDIENCE=your-application-audience
HSR_CF_ALLOWED_EMAILS=you@example.com
HSR_ACCESS_CODE=
HSR_PUBLIC_PREFIX=/tools/hsr/
```

配置缺失时服务会拒绝启动。后端使用指定团队的 JWKS 核对签名、算法、签发者、受众、时效、用户标识和邮箱白名单。单独的邮箱请求头无法认证。此模式关闭旧口令管理登录，数据更新按[候选审核流程](data-maintenance.md#启用与回滚)执行。

## 代理与验收

下面是本站的代理约定。统一后台与反向代理在主仓库之外维护，改动部署时另行核对实际配置。

- Access 覆盖 `/admin`、`/admin/` 和所有子路径，包括静态资源与 API。
- 博客后台在 `127.0.0.1:8091` 验证身份，仅将允许的 `/admin/api/hsr/*` 请求转发到 `127.0.0.1:8765/api/v1/admin/*`，传递 Access 令牌。源站监听回环地址，通过 Tunnel 回源。
- 后台资源返回 `private, no-store`。公开站点封闭管理接口与旧后台资源路径。

本地执行 `.\.venv\Scripts\python.exe -m pytest -q tests/test_access.py tests/test_candidates.py`，验证源站身份校验和候选隔离。部署后另查未登录与无权限访问、旧入口、直接回源、管理员登录、静态资源、分块上传和候选任务。只有在部署环境才能验证实际的边缘策略。

[认证实现](../backend/cloudflare_access.py) · [Cloudflare 令牌验证文档](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/)
