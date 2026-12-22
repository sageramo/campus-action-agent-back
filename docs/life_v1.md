# 六司加密同步与论文池（后端 2.0）

## 加密同步 `/api/v3/life/*`（需登录）

浏览器用口令经 PBKDF2-SHA256（60 万轮）派生两把钥匙：一把加密，一把给编号做 HMAC。口令和钥匙不离开设备。

| 接口 | 用途 |
| --- | --- |
| `GET /api/v3/life/vault` | 有没有印信、盐、轮数、校验密文、条数 |
| `POST /api/v3/life/vault` | 设一方新印，或删除云端密文 |
| `POST /api/v3/life/sync` | 上传 `{id, hlc, iv, ct}`，并取回游标 `since` 之后的 |

服务器只有一条合并规则：同一编号留逻辑时钟大的那条。删除也藏在密文里。每条明文先补齐到 256 字节的整数倍，长度不泄露内容。服务器仍能看到的：账号、条数、每次同步的时间和大致大小。

表为 `life_vaults`、`life_records`，启动时自动建；SQLite 上已测，Postgres 尚未实测。

## 论文池 `GET /api/v3/papers?cats=cs.RO,cs.CV`

无需登录。`cats` 只接受白名单里的栏目。主源是 arXiv 的 OAI-PMH（约 2 秒一栏），没有旧池可用时才退到查询接口（慢，且容易被限流）。结果按栏目缓存；取不到新的就给旧池并标 `stale`。服务器不接收用户的兴趣，排序在浏览器里完成。

## 本地数据库

默认写在 `data/sixu_cloud.db`，已加入 `.gitignore`；用 `SIXU_DB_PATH` 可以改到别处。
