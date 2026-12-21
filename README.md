# astrbot_plugin_mc_status

适用于 AstrBot v4 的 Minecraft 服务器状态与管理插件（基于 OPanel Open API + RCON + Easy Whitelist Mod）。

## 功能与指令

### 普通玩家
| 短指令 | 兼容旧指令 | 说明 |
|---|---|---|
| `/服` | `/查询` | 查看服务器是否在线及人数（无人显示 `在线玩家：暂无`，有人只显示人数） |
| `/tps` | `/性能` | 查看 CPU 占用、TPS、系统/JVM 内存、网络上行/下行速率 |
| `/我` | `/玩家` | 查询自己绑定的玩家信息（不显示 UUID，含在线状态、模式、封禁状态、游玩时长）；多绑定时回复 `1~3` 选择 |
| — | `/玩家 <ID>` | 直接查询指定玩家信息 |
| — | `/玩家 绑定 <ID>` | 仅绑定 QQ 与游戏 ID（最多 3 个，防重复绑定） |
| — | `/玩家 解绑 <ID>` | 仅解绑自己 QQ 绑定的游戏 ID |
| `/白 <java\|基岩> <ID>` | `/绑定`、`/绑定白名单` | 执行 `easywhitelist add` 添加白名单并自动绑定 QQ（基岩版自动补 `.` 前缀） |
| `/退白 <ID>` | `/解绑`、`/解绑白名单` | 只能解绑自己 QQ 绑定的 ID，执行 `easywhitelist remove` |

### 仅限群主 / 管理员（群内）
| 指令 | 说明 |
|---|---|
| `/ban <ID> [原因]` | 执行 `easyban` 服务器底层封禁玩家 |
| `/unban <ID>` | 执行 `easypardon` 解除封禁 |
| `/换绑 <旧QQ> <新QQ> <ID>` | 将已绑定的游戏 ID 转移到新 QQ 号（游戏内白名单保持不变） |

### 群提醒与自动功能
- `/绑定进服提醒` / `/解绑进服提醒`：管理玩家进服提醒与新成员入群引导的目标 QQ 群。
- 定时轮询 `/open-api/players`，新玩家进服自动发送 `玩家ID YYYY-MM-DD HH:MM:SS`（北京时间）。
- 自动统计玩家累计游玩时长与本次在线时长（保存到本地 `state.json`，不会被 Git 覆盖）。
- 新成员入群自动 `@新成员` 发送绑定白名单与常用短指令引导。
- **白名单关键词自动回复（v1.4.0）**：有人提到 `白名单`、`加白`、`绑白`、`怎么进服` 等关键词时，自动 `@对方` 提示如何绑定（默认同群 60 秒冷却防刷屏，忽略 `/` 开头的指令，可在 WebUI 自定义关键词与开关）。

## 在服务器上从 GitHub 更新插件（不覆盖配置与绑定数据）

### 首次绑定 Git 仓库（只需执行一次）
```bash
cd /root/astrbot/data/plugins/astrbot_plugin_mc_status
git init -b main
git remote add origin https://github.com/nikanshenme123-gif/astrbot_plugin_mc_status.git
git fetch origin
git reset --hard origin/main
docker restart astrbot
```
（`state.json` 已在 `.gitignore` 中，且插件配置在 `/root/astrbot/data/config/astrbot_plugin_mc_status_config.json`，不会被覆盖。）

### 以后每次一键更新
```bash
cd /root/astrbot/data/plugins/astrbot_plugin_mc_status && git pull && docker restart astrbot
```
> 若服务器直连 GitHub 较慢，也可把仓库地址换成可用的 GitHub 加速前缀后再 `git pull`，或在 AstrBot WebUI 插件页直接更新。
