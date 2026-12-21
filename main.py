import asyncio
import json
import os
import re
import struct
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import At, Plain
from astrbot.api.star import Context, Star, register
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType

SHANGHAI_TZ = timezone(timedelta(hours=8))
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
MAX_BINDS_PER_QQ = 3
PENDING_SELECT_TTL = 60
PLAYER_ID_RE = re.compile(r"^[A-Za-z0-9_.]{1,32}$")
JAVA_ALIASES = {"java", "je", "pc", "java版", "电脑", "电脑版"}
BEDROCK_ALIASES = {"be", "pe", "bedrock", "基岩", "基岩版", "手机", "手机版"}
ADMIN_ROLES = {"owner", "admin"}

GAMEMODE_MAP = {
    "survival": "生存",
    "creative": "创造",
    "adventure": "冒险",
    "spectator": "旁观",
}

WELCOME_TEXT = (
    " 欢迎加入服务器！\n"
    "请先绑定白名单（自动绑定你的 QQ，最多 3 个 ID）：\n"
    "• Java 版：/白 java 你的ID\n"
    "• 基岩版：/白 基岩 你的ID\n"
    "\n"
    "常用短指令：\n"
    "• /服（或 /查询）— 查看服务器是否在线及人数\n"
    "• /tps（或 /性能）— 查看 CPU、TPS、内存等性能\n"
    "• /我（或 /玩家）— 查看自己绑定的游戏信息\n"
    "• /退白 你的ID — 解除自己绑定的白名单\n"
    "（如需更换绑定 QQ 号，请联系群主或管理员使用 /换绑）"
)

DEFAULT_WHITELIST_KEYWORDS = "白名单,加白,绑白,申请白名单,绑定白名单,怎么进服,进不去服,whitelist"

WHITELIST_HELP_TEXT = (
    " 绑定白名单请发送（自动绑定你的 QQ，最多 {max_binds} 个 ID）：\n"
    "• Java 版：/白 java 你的ID\n"
    "• 基岩版：/白 基岩 你的ID\n"
    "常用：/服（查在线）、/tps（查性能）、/我（查自己）、/退白 你的ID\n"
    "（如需更换绑定 QQ 号，请联系群主或管理员使用 /换绑）"
)


async def _rcon_execute(host: str, port: int, password: str, command: str, timeout: float = 8.0) -> str:
    """使用纯标准库通过 RCON 发送单条 Minecraft 控制台指令"""
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    try:
        async def send_pkt(req_id: int, ptype: int, body: str) -> None:
            data = struct.pack("<ii", req_id, ptype) + body.encode("utf-8") + b"\x00\x00"
            writer.write(struct.pack("<i", len(data)) + data)
            await writer.drain()

        async def recv_pkt() -> tuple[int, int, str]:
            raw_len = await asyncio.wait_for(reader.readexactly(4), timeout=timeout)
            length = struct.unpack("<i", raw_len)[0]
            if length < 10 or length > 65536:
                raise RuntimeError(f"RCON 响应长度异常: {length}")
            buf = await asyncio.wait_for(reader.readexactly(length), timeout=timeout)
            req_id, ptype = struct.unpack("<ii", buf[:8])
            body = buf[8:-2].decode("utf-8", errors="replace")
            return req_id, ptype, body

        await send_pkt(1, 3, password)
        auth_id, _, _ = await recv_pkt()
        if auth_id == -1:
            raise PermissionError("RCON 认证失败，请检查密码")

        await send_pkt(2, 2, command)
        _, _, resp_body = await recv_pkt()
        return resp_body.strip()
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


def _format_bytes_rate(bps: float) -> str:
    if bps >= 1024 * 1024:
        return f"{bps / (1024 * 1024):.2f} MB/s"
    if bps >= 1024:
        return f"{bps / 1024:.2f} KB/s"
    return f"{bps:.0f} B/s"


def _format_duration_seconds(seconds: float | int) -> str:
    total_seconds = max(0, int(seconds))
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    if minutes:
        parts.append(f"{minutes}分钟")
    if not parts:
        parts.append(f"{secs}秒")
    return " ".join(parts)


def _format_uptime(uptime_ms: float | int) -> str:
    return _format_duration_seconds(int(uptime_ms // 1000))


def _format_memory_bytes(num_bytes: float | int) -> str:
    gb = num_bytes / (1024 ** 3)
    if gb >= 1024:
        return f"{gb / 1024:.2f} TB"
    return f"{gb:.1f} GB"


def _strip_cmd_prefix(text: str, prefixes: tuple[str, ...]) -> str:
    raw = (text or "").strip()
    for p in prefixes:
        if raw.startswith(f"/{p}"):
            return raw[len(p) + 1:].strip()
        if raw.startswith(p):
            return raw[len(p):].strip()
    return raw


@register(
    "astrbot_plugin_mc_status",
    "custom",
    "通过 Open API 与 RCON 提供查询、性能、游玩时长、QQ绑定、白名单、封禁/解封、换绑、入群引导及关键词自动回复",
    "1.4.0",
)
class McStatusPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._poll_task: asyncio.Task | None = None
        self._online_players: dict[str, str] | None = None
        self._pending_select: dict[tuple[str, str], tuple[float, list[str]]] = {}
        self._last_keyword_reply_ts: dict[str, float] = {}
        self._state: dict[str, Any] = self._load_state()

    def _load_state(self) -> dict[str, Any]:
        default_state: dict[str, Any] = {"bindings": {}, "playtime": {}}
        if not os.path.exists(STATE_FILE):
            return default_state
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("bindings", {})
                data.setdefault("playtime", {})
                return data
        except Exception as e:
            logger.warning(f"[mc_status] 读取状态文件失败，将重新初始化: {e}")
        return default_state

    def _save_state(self) -> None:
        try:
            tmp_path = STATE_FILE + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self._state, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, STATE_FILE)
        except Exception as e:
            logger.warning(f"[mc_status] 保存状态文件失败: {e}")

    def _base_url(self) -> str:
        return str(self.config.get("base_url", "http://play.simpfun.cn:21791")).rstrip("/")

    def _platform_id(self) -> str:
        return str(self.config.get("platform_id", "qq")).strip() or "qq"

    def _poll_interval(self) -> int:
        try:
            return max(3, int(self.config.get("poll_interval", 10)))
        except (TypeError, ValueError):
            return 10

    def _timeout(self) -> int:
        try:
            return max(2, int(self.config.get("request_timeout", 8)))
        except (TypeError, ValueError):
            return 8

    def _max_binds(self) -> int:
        try:
            return max(1, int(self.config.get("max_binds_per_qq", MAX_BINDS_PER_QQ)))
        except (TypeError, ValueError):
            return MAX_BINDS_PER_QQ

    def _get_notify_groups(self) -> list[str]:
        raw = str(self.config.get("notify_groups", "")).replace("，", ",")
        groups: list[str] = []
        for item in raw.split(","):
            g = item.strip()
            if g and g not in groups:
                groups.append(g)
        return groups

    def _save_notify_groups(self, groups: list[str]) -> None:
        self.config["notify_groups"] = ",".join(groups)
        save_fn = getattr(self.config, "save_config", None)
        if callable(save_fn):
            save_fn()

    def _get_bindings(self, user_id: str) -> list[str]:
        bindings = self._state.setdefault("bindings", {})
        lst = bindings.get(str(user_id), [])
        if not isinstance(lst, list):
            return []
        return [str(x) for x in lst if str(x).strip()]

    def _set_bindings(self, user_id: str, lst: list[str]) -> None:
        bindings = self._state.setdefault("bindings", {})
        if lst:
            bindings[str(user_id)] = lst
        else:
            bindings.pop(str(user_id), None)
        self._save_state()

    def _find_owner_qq(self, player_id: str) -> tuple[str | None, str | None]:
        """查找某个游戏 ID 当前被哪个 QQ 绑定，返回 (qq_id, bound_name)"""
        target_low = player_id.strip().lower()
        target_dot = target_low if target_low.startswith(".") else f".{target_low}"
        bindings = self._state.get("bindings", {})
        for qq_id, id_list in bindings.items():
            if not isinstance(id_list, list):
                continue
            for name in id_list:
                n_low = str(name).strip().lower()
                if n_low == target_low or n_low == target_dot:
                    return str(qq_id), str(name)
        return None, None

    async def _is_group_admin_or_owner(self, event: AstrMessageEvent) -> bool:
        """严格校验发送者是否为当前 QQ 群的群主或管理员"""
        gid = str(event.get_group_id() or "").strip()
        uid = str(event.get_sender_id() or "").strip()
        if not gid or not uid:
            return False

        raw_msg = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if isinstance(raw_msg, dict):
            sender = raw_msg.get("sender")
            if isinstance(sender, dict):
                role = str(sender.get("role") or "").strip().lower()
                if role in ADMIN_ROLES:
                    return True
                if role == "member":
                    return False

        # 如果事件没有附带 role 字段，主动向 OneBot 协议端查询群成员身份
        bot = getattr(event, "bot", None)
        if bot is not None and hasattr(bot, "api") and hasattr(bot.api, "call_action"):
            try:
                info = await bot.api.call_action(
                    "get_group_member_info",
                    group_id=int(gid),
                    user_id=int(uid),
                    no_cache=True,
                )
                if isinstance(info, dict):
                    role = str(info.get("role") or "").strip().lower()
                    return role in ADMIN_ROLES
            except Exception as e:
                logger.warning(f"[mc_status] 查询群成员权限失败 ({gid}/{uid}): {e}")
        return False

    def _player_key(self, p: dict[str, Any]) -> str:
        uid = str(p.get("uuid") or "").strip().lower()
        if uid:
            return uid
        return str(p.get("name") or "").strip().lower()

    def _get_playtime_record(self, key: str, name: str = "") -> dict[str, Any]:
        pt = self._state.setdefault("playtime", {})
        rec = pt.get(key)
        if not isinstance(rec, dict):
            rec = {"name": name, "total_seconds": 0.0, "session_start": None}
            pt[key] = rec
        if name:
            rec["name"] = name
        return rec

    def _flush_active_sessions(self, now_ts: float) -> bool:
        pt = self._state.get("playtime", {})
        changed = False
        for rec in pt.values():
            if not isinstance(rec, dict):
                continue
            start = rec.get("session_start")
            if isinstance(start, (int, float)):
                delta = max(0.0, now_ts - float(start))
                rec["total_seconds"] = float(rec.get("total_seconds") or 0.0) + delta
                rec["session_start"] = None
                changed = True
        return changed

    async def _fetch_json(self, path: str) -> dict[str, Any]:
        url = f"{self._base_url()}{path}"
        timeout = aiohttp.ClientTimeout(total=self._timeout())
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                resp.raise_for_status()
                data = await resp.json(content_type=None)
                if not isinstance(data, dict):
                    raise ValueError("接口返回格式不是 JSON 对象")
                return data

    async def _run_rcon(self, command: str) -> str:
        host = str(self.config.get("rcon_host", "")).strip()
        password = str(self.config.get("rcon_password", ""))
        try:
            port = int(self.config.get("rcon_port", 25575))
        except (TypeError, ValueError):
            port = 25575
        if not host or not password:
            raise RuntimeError("尚未配置 RCON 地址或密码")
        return await _rcon_execute(host, port, password, command, timeout=float(self._timeout()))

    async def initialize(self):
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll_players_loop())
            logger.info("[mc_status] 玩家进服监控与时长统计任务已启动 (v1.3.0)")

    async def terminate(self):
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
        if self._flush_active_sessions(time.time()):
            self._save_state()
        logger.info("[mc_status] 玩家进服监控任务已停止")

    async def _broadcast_join(self, player_name: str, join_time: str) -> None:
        groups = self._get_notify_groups()
        if not groups:
            return
        text = f"{player_name} {join_time}"
        platform_id = self._platform_id()
        for gid in groups:
            try:
                session = MessageSession(
                    platform_name=platform_id,
                    message_type=MessageType.GROUP_MESSAGE,
                    session_id=str(gid),
                )
                chain = MessageChain([Plain(text)])
                await self.context.send_message(session, chain)
                logger.info(f"[mc_status] 已推送进服提醒到群 {gid}: {text}")
            except Exception as e:
                logger.warning(f"[mc_status] 推送进服提醒到群 {gid} 失败: {e}")

    async def _poll_players_loop(self):
        await asyncio.sleep(3)
        while True:
            try:
                data = await self._fetch_json("/open-api/players")
                if data.get("code") == 200 and isinstance(data.get("players"), list):
                    now_ts = time.time()
                    current_online: dict[str, str] = {}
                    for p in data["players"]:
                        if isinstance(p, dict) and p.get("isOnline") and p.get("name"):
                            current_online[self._player_key(p)] = str(p["name"])

                    state_changed = False
                    if self._online_players is None:
                        if self._flush_active_sessions(now_ts):
                            state_changed = True
                        for key, name in current_online.items():
                            rec = self._get_playtime_record(key, name)
                            rec["session_start"] = now_ts
                            state_changed = True
                        self._online_players = current_online
                    else:
                        joined_keys = [k for k in current_online if k not in self._online_players]
                        left_keys = [k for k in self._online_players if k not in current_online]

                        if joined_keys:
                            now_str = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
                            for key in sorted(joined_keys, key=lambda k: current_online[k]):
                                name = current_online[key]
                                rec = self._get_playtime_record(key, name)
                                rec["session_start"] = now_ts
                                state_changed = True
                                await self._broadcast_join(name, now_str)

                        for key in left_keys:
                            name = self._online_players[key]
                            rec = self._get_playtime_record(key, name)
                            start = rec.get("session_start")
                            if isinstance(start, (int, float)):
                                rec["total_seconds"] = float(rec.get("total_seconds") or 0.0) + max(0.0, now_ts - float(start))
                            rec["session_start"] = None
                            state_changed = True

                        self._online_players = current_online

                    if state_changed:
                        self._save_state()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[mc_status] 轮询玩家列表失败: {e}")
            await asyncio.sleep(self._poll_interval())

    async def _query_player_text(self, target: str) -> str:
        """按玩家 ID 或 UUID 查询并格式化为可读文本（不展示 UUID）"""
        pdata = await self._fetch_json("/open-api/players")
        if pdata.get("code") != 200 or not isinstance(pdata.get("players"), list):
            err = pdata.get("error") or pdata.get("code")
            return f"查询玩家列表失败：{err}"

        t_lower = target.strip().lower()
        matched: dict[str, Any] | None = None
        for p in pdata["players"]:
            if not isinstance(p, dict):
                continue
            name = str(p.get("name") or "")
            uuid = str(p.get("uuid") or "")
            if name.lower() == t_lower or uuid.lower() == t_lower:
                matched = p
                break

        if not matched:
            return f"未找到玩家：{target}"

        detail = matched
        uuid = str(matched.get("uuid") or "").strip()
        if uuid:
            try:
                d = await self._fetch_json(f"/open-api/players/{uuid}")
                if d.get("code") == 200:
                    detail = d
            except Exception:
                pass

        name = str(detail.get("name") or matched.get("name") or target)
        is_online = bool(detail.get("isOnline"))
        is_banned = bool(detail.get("isBanned"))
        ban_reason = str(detail.get("banReason") or "").strip()
        gamemode_raw = str(detail.get("gamemode") or "").lower()
        gamemode = GAMEMODE_MAP.get(gamemode_raw, gamemode_raw or "未知")

        status_text = "在线" if is_online else "离线"
        if is_banned and ban_reason:
            ban_text = f"已封禁（原因：{ban_reason}）"
        elif is_banned:
            ban_text = "已封禁"
        else:
            ban_text = "正常"

        key = self._player_key(detail)
        rec = self._state.get("playtime", {}).get(key, {})
        total_secs = float(rec.get("total_seconds") or 0.0) if isinstance(rec, dict) else 0.0
        session_start = rec.get("session_start") if isinstance(rec, dict) else None
        current_session_secs = 0.0
        if is_online and isinstance(session_start, (int, float)):
            current_session_secs = max(0.0, time.time() - float(session_start))
            total_secs += current_session_secs

        lines = [
            f"玩家：{name}",
            f"状态：{status_text}",
            f"游戏模式：{gamemode}",
            f"封禁状态：{ban_text}",
        ]
        if is_online and current_session_secs > 0:
            lines.append(f"本次在线：{_format_duration_seconds(current_session_secs)}")
        lines.append(f"累计游玩：{_format_duration_seconds(total_secs)}（自开启记录起）")
        return "\n".join(lines)

    async def _build_monitor_text(self) -> str:
        try:
            data = await self._fetch_json("/open-api/monitor")
        except Exception as e:
            return f"获取服务器性能失败：{e}"

        if data.get("code") != 200:
            err = data.get("error") or data.get("code")
            return f"服务器性能接口返回异常：{err}"

        cpu = data.get("cpu")
        memory = data.get("memory")
        jvm_mem = data.get("jvmMemory")
        tps = data.get("tps")
        net_up = float(data.get("networkUpload") or 0)
        net_down = float(data.get("networkDownload") or 0)

        lines = [
            "📊 服务器实时性能",
            f"CPU 占用：{float(cpu):.1f}%" if cpu is not None else "CPU 占用：未知",
            f"TPS：{float(tps):.2f}" if tps is not None else "TPS：未知",
            f"系统内存：{float(memory):.1f}%" if memory is not None else "系统内存：未知",
            f"JVM 内存：{float(jvm_mem):.1f}%" if jvm_mem is not None else "JVM 内存：未知",
            f"网络上行：{_format_bytes_rate(net_up)}",
            f"网络下行：{_format_bytes_rate(net_down)}",
        ]
        return "\n".join(lines)

    async def _build_info_text(self) -> str:
        try:
            info = await self._fetch_json("/open-api/info")
        except Exception as e:
            return f"🔴 服务器离线或接口无法访问：{e}"

        if info.get("code") != 200:
            err = info.get("error") or info.get("code")
            return f"🔴 服务器异常：{err}"

        motd = info.get("motd") or "未命名服务器"
        max_players = info.get("maxPlayerCount", "?")
        port = info.get("port", "?")
        whitelist = "开启" if info.get("whitelist") else "关闭"
        uptime = _format_uptime(info.get("uptime", 0))
        system = info.get("system") or {}
        java_ver = system.get("java", "未知")
        jvm_total = system.get("jvmMemory")

        online_names: list[str] = []
        try:
            pdata = await self._fetch_json("/open-api/players")
            if pdata.get("code") == 200 and isinstance(pdata.get("players"), list):
                online_names = [
                    str(p.get("name"))
                    for p in pdata["players"]
                    if isinstance(p, dict) and p.get("isOnline") and p.get("name")
                ]
        except Exception:
            pass

        lines = [
            f"🟢 服务器在线 | {motd}",
            f"在线人数：{len(online_names)} / {max_players}",
        ]
        if not online_names:
            lines.append("在线玩家：暂无")
        lines.extend([
            f"端口：{port} | 白名单：{whitelist}",
            f"运行时间：{uptime}",
            f"Java：{java_ver}",
        ])
        if jvm_total:
            lines.append(f"分配 JVM 内存：{_format_memory_bytes(jvm_total)}")
        return "\n".join(lines)

    @filter.command("性能", alias={"tps", "TPS"})
    async def cmd_monitor(self, event: AstrMessageEvent):
        """查询服务器性能指标（短指令：/tps）"""
        yield event.plain_result(await self._build_monitor_text())

    @filter.command("查询", alias={"服"})
    async def cmd_info(self, event: AstrMessageEvent):
        """查询服务器是否在线及基本信息（短指令：/服）"""
        yield event.plain_result(await self._build_info_text())

    @filter.command("玩家", alias={"我"})
    async def cmd_player(self, event: AstrMessageEvent):
        """查询玩家信息或管理 QQ 绑定（短指令：/我）"""
        raw = _strip_cmd_prefix(event.message_str or "", ("玩家", "我"))
        user_id = str(event.get_sender_id() or "").strip()
        origin = str(getattr(event, "unified_msg_origin", "") or "")
        max_binds = self._max_binds()

        if not raw:
            bound = self._get_bindings(user_id)
            if not bound:
                yield event.plain_result(
                    f"你还没有绑定游戏 ID（绑定白名单需要同时绑定 QQ）。\n"
                    f"Java 版：/白 java 你的ID\n"
                    f"基岩版：/白 基岩 你的ID\n"
                    f"（最多可绑定 {max_binds} 个 ID）"
                )
                return
            if len(bound) == 1:
                try:
                    yield event.plain_result(await self._query_player_text(bound[0]))
                except Exception as e:
                    yield event.plain_result(f"查询玩家失败：{e}")
                return
            self._pending_select[(user_id, origin)] = (time.time() + PENDING_SELECT_TTL, bound)
            lines = [f"你已绑定 {len(bound)} 个游戏 ID，请回复 1~{len(bound)} 查询对应信息："]
            for idx, pid in enumerate(bound, start=1):
                lines.append(f"{idx} {pid}")
            yield event.plain_result("\n".join(lines))
            return

        parts = raw.split(None, 1)
        sub = parts[0]
        arg = parts[1].strip() if len(parts) > 1 else ""

        if sub == "绑定":
            if not arg:
                yield event.plain_result("用法：/玩家 绑定 你的游戏ID（或直接用 /白 <java|基岩> 你的ID）")
                return
            owner_qq, owner_name = self._find_owner_qq(arg)
            if owner_qq and owner_qq != user_id:
                yield event.plain_result(
                    f"游戏 ID {owner_name} 已被其他 QQ 绑定，不能重复绑定。\n"
                    f"如果这是你的账号且换了新 QQ，请联系群主或管理员使用 /换绑 {owner_qq} {user_id} {owner_name}"
                )
                return
            bound = self._get_bindings(user_id)
            if any(x.lower() == arg.lower() for x in bound):
                yield event.plain_result(f"你已经绑定过 {arg} 了（当前 {len(bound)}/{max_binds}）。")
                return
            if len(bound) >= max_binds:
                bound_str = "、".join(bound)
                yield event.plain_result(
                    f"每个 QQ 号最多只能绑定 {max_binds} 个游戏 ID。\n"
                    f"当前已绑定：{bound_str}\n"
                    f"如需更换，请先发送 /退白 要移除的ID 或 /玩家 解绑 要移除的ID"
                )
                return
            display_name = arg
            try:
                pdata = await self._fetch_json("/open-api/players")
                if pdata.get("code") == 200 and isinstance(pdata.get("players"), list):
                    for p in pdata["players"]:
                        if isinstance(p, dict) and str(p.get("name") or "").lower() == arg.lower():
                            display_name = str(p["name"])
                            break
            except Exception:
                pass
            bound.append(display_name)
            self._set_bindings(user_id, bound)
            yield event.plain_result(
                f"绑定成功：{display_name}（当前 {len(bound)}/{max_binds}）\n"
                f"之后直接发送 /我 或 /玩家 即可查询。"
            )
            return

        if sub == "解绑":
            if not arg:
                yield event.plain_result("用法：/玩家 解绑 要移除的游戏ID")
                return
            bound = self._get_bindings(user_id)
            new_bound = [x for x in bound if x.lower() != arg.lower()]
            if len(new_bound) == len(bound):
                yield event.plain_result(f"你的绑定列表中没有找到 {arg}。")
                return
            self._set_bindings(user_id, new_bound)
            yield event.plain_result(f"已解绑：{arg}（当前 {len(new_bound)}/{max_binds}）")
            return

        try:
            yield event.plain_result(await self._query_player_text(raw))
        except Exception as e:
            yield event.plain_result(f"查询玩家失败：{e}")

    @filter.command("绑定白名单", alias={"白", "绑定"})
    async def cmd_bind_whitelist(self, event: AstrMessageEvent):
        """自助绑定白名单并绑定 QQ（短指令：/白 <java|基岩> <玩家ID>）"""
        raw = _strip_cmd_prefix(event.message_str or "", ("绑定白名单", "绑定", "白"))
        parts = raw.split()
        if len(parts) < 2:
            yield event.plain_result(
                "用法：/白 <版本> <玩家ID>\n"
                "示例：\n"
                "  /白 java Steve\n"
                "  /白 基岩 MyBedrockID"
            )
            return

        edition_raw = parts[0].strip().lower()
        player_id = parts[1].strip()
        if edition_raw in JAVA_ALIASES:
            edition = "Java 版"
            final_id = player_id.lstrip(".")
        elif edition_raw in BEDROCK_ALIASES:
            edition = "基岩版"
            final_id = player_id if player_id.startswith(".") else f".{player_id}"
        else:
            yield event.plain_result("版本仅支持：java（或 pc/je）、基岩（或 be/pe/bedrock）")
            return

        if not PLAYER_ID_RE.match(final_id):
            yield event.plain_result("玩家 ID 格式不合法，仅允许字母、数字、下划线和点号（最长 32 位）。")
            return

        user_id = str(event.get_sender_id() or "").strip()
        owner_qq, owner_name = self._find_owner_qq(final_id)
        if owner_qq and owner_qq != user_id:
            yield event.plain_result(
                f"游戏 ID {owner_name} 已被其他 QQ 绑定，不能重复绑定。\n"
                f"如果这是你的账号且换了新 QQ，请联系群主或管理员执行：\n"
                f"/换绑 {owner_qq} {user_id} {owner_name}"
            )
            return

        bound = self._get_bindings(user_id)
        max_binds = self._max_binds()
        if any(x.lower() == final_id.lower() for x in bound):
            yield event.plain_result(f"你已经绑定过 {final_id} 了（当前 {len(bound)}/{max_binds}）。")
            return
        if len(bound) >= max_binds:
            bound_str = "、".join(bound)
            yield event.plain_result(
                f"每个 QQ 号最多只能绑定 {max_binds} 个游戏 ID。\n"
                f"当前已绑定：{bound_str}\n"
                f"如需更换，请先发送：/退白 要移除的ID"
            )
            return

        try:
            resp = await self._run_rcon(f"easywhitelist add {final_id}")
        except Exception as e:
            logger.warning(f"[mc_status] RCON 添加白名单失败 ({final_id}): {e}")
            yield event.plain_result(f"添加白名单失败：{e}")
            return

        bound.append(final_id)
        self._set_bindings(user_id, bound)
        detail = f"\n服务器返回：{resp}" if resp else ""
        yield event.plain_result(
            f"✅ 白名单与 QQ 绑定成功！\n"
            f"版本：{edition}\n"
            f"玩家 ID：{final_id}\n"
            f"当前绑定数：{len(bound)}/{max_binds}{detail}\n"
            f"之后直接发送 /我 或 /玩家 即可查询状态。"
        )

    @filter.command("解绑白名单", alias={"退白", "解绑"})
    async def cmd_unbind_whitelist(self, event: AstrMessageEvent):
        """解除自己已绑定的白名单（短指令：/退白 <玩家ID>）"""
        target = _strip_cmd_prefix(event.message_str or "", ("解绑白名单", "解绑", "退白")).strip()
        if not target:
            yield event.plain_result("用法：/退白 <玩家ID>")
            return

        user_id = str(event.get_sender_id() or "").strip()
        bound = self._get_bindings(user_id)
        matched = next(
            (x for x in bound if x.lower() == target.lower() or x.lower() == f".{target.lower()}"),
            None,
        )
        if not matched:
            yield event.plain_result(f"你的绑定列表中没有找到 {target}，只能解绑自己 QQ 绑定的 ID。")
            return

        if not PLAYER_ID_RE.match(matched):
            yield event.plain_result("绑定记录中的玩家 ID 格式异常，请联系管理员处理。")
            return

        try:
            resp = await self._run_rcon(f"easywhitelist remove {matched}")
        except Exception as e:
            logger.warning(f"[mc_status] RCON 移除白名单失败 ({matched}): {e}")
            yield event.plain_result(f"移除白名单失败：{e}")
            return

        new_bound = [x for x in bound if x != matched]
        self._set_bindings(user_id, new_bound)
        detail = f"\n服务器返回：{resp}" if resp else ""
        yield event.plain_result(
            f"已移除白名单并解绑：{matched}（当前 {len(new_bound)}/{self._max_binds()}）{detail}"
        )

    @filter.command("ban")
    async def cmd_ban(self, event: AstrMessageEvent):
        """仅限群主/管理员：服务器底层封禁玩家 /ban <ID> [原因]"""
        if not event.get_group_id():
            yield event.plain_result("该指令仅限群主或管理员在群内使用。")
            return
        if not await self._is_group_admin_or_owner(event):
            yield event.plain_result("⛔ 权限不足：/ban 仅限群主和管理员使用。")
            return

        raw = _strip_cmd_prefix(event.message_str or "", ("ban", "BAN"))
        parts = raw.split(None, 1)
        if not parts:
            yield event.plain_result("用法：/ban <玩家ID> [封禁原因]")
            return

        target = parts[0].strip()
        reason = parts[1].strip() if len(parts) > 1 else ""
        if not PLAYER_ID_RE.match(target):
            yield event.plain_result("玩家 ID 格式不合法，仅允许字母、数字、下划线和点号（最长 32 位）。")
            return
        # 清理原因里的换行/控制字符
        reason = " ".join(reason.split())[:80]

        cmd = f"easyban {target}" if not reason else f"easyban {target} {reason}"
        try:
            resp = await self._run_rcon(cmd)
        except Exception as e:
            logger.warning(f"[mc_status] RCON ban 失败 ({target}): {e}")
            yield event.plain_result(f"封禁失败：{e}")
            return

        logger.info(f"[mc_status] 管理员 {event.get_sender_id()} 执行 {cmd} -> {resp}")
        detail = f"\n服务器返回：{resp}" if resp else ""
        reason_line = f"\n原因：{reason}" if reason else ""
        yield event.plain_result(f"🔨 已封禁玩家：{target}{reason_line}{detail}")

    @filter.command("unban")
    async def cmd_unban(self, event: AstrMessageEvent):
        """仅限群主/管理员：解除服务器封禁 /unban <ID>"""
        if not event.get_group_id():
            yield event.plain_result("该指令仅限群主或管理员在群内使用。")
            return
        if not await self._is_group_admin_or_owner(event):
            yield event.plain_result("⛔ 权限不足：/unban 仅限群主和管理员使用。")
            return

        target = _strip_cmd_prefix(event.message_str or "", ("unban", "UNBAN")).strip()
        if not target:
            yield event.plain_result("用法：/unban <玩家ID>")
            return
        if not PLAYER_ID_RE.match(target):
            yield event.plain_result("玩家 ID 格式不合法，仅允许字母、数字、下划线和点号（最长 32 位）。")
            return

        try:
            resp = await self._run_rcon(f"easypardon {target}")
        except Exception as e:
            logger.warning(f"[mc_status] RCON unban 失败 ({target}): {e}")
            yield event.plain_result(f"解封失败：{e}")
            return

        logger.info(f"[mc_status] 管理员 {event.get_sender_id()} 执行 easypardon {target} -> {resp}")
        detail = f"\n服务器返回：{resp}" if resp else ""
        yield event.plain_result(f"✅ 已解除封禁：{target}{detail}")

    @filter.command("换绑")
    async def cmd_rebind(self, event: AstrMessageEvent):
        """仅限群主/管理员：将已绑定的游戏 ID 转移到新 QQ 号 /换绑 <旧QQ> <新QQ> <ID>"""
        if not event.get_group_id():
            yield event.plain_result("该指令仅限群主或管理员在群内使用。")
            return
        if not await self._is_group_admin_or_owner(event):
            yield event.plain_result("⛔ 权限不足：/换绑 仅限群主和管理员使用。")
            return

        raw = _strip_cmd_prefix(event.message_str or "", ("换绑",))
        parts = raw.split()
        if len(parts) < 3:
            yield event.plain_result("用法：/换绑 <旧QQ号> <新QQ号> <游戏ID>")
            return

        old_qq = parts[0].strip()
        new_qq = parts[1].strip()
        target_id = parts[2].strip()
        if not (old_qq.isdigit() and new_qq.isdigit()):
            yield event.plain_result("旧 QQ 号和新 QQ 号必须是纯数字。")
            return
        if old_qq == new_qq:
            yield event.plain_result("旧 QQ 号和新 QQ 号相同，无需换绑。")
            return

        old_bound = self._get_bindings(old_qq)
        matched = next(
            (x for x in old_bound if x.lower() == target_id.lower() or x.lower() == f".{target_id.lower()}"),
            None,
        )
        if not matched:
            yield event.plain_result(f"在旧 QQ（{old_qq}）的绑定列表中没有找到游戏 ID：{target_id}")
            return

        new_bound = self._get_bindings(new_qq)
        max_binds = self._max_binds()
        if len(new_bound) >= max_binds:
            yield event.plain_result(
                f"新 QQ（{new_qq}）已绑定满 {max_binds} 个 ID（{'、'.join(new_bound)}），请先解绑一个。"
            )
            return

        old_bound = [x for x in old_bound if x != matched]
        if not any(x.lower() == matched.lower() for x in new_bound):
            new_bound.append(matched)

        bindings = self._state.setdefault("bindings", {})
        if old_bound:
            bindings[old_qq] = old_bound
        else:
            bindings.pop(old_qq, None)
        bindings[new_qq] = new_bound
        self._save_state()

        logger.info(f"[mc_status] 管理员 {event.get_sender_id()} 将 {matched} 从 {old_qq} 换绑到 {new_qq}")
        yield event.plain_result(
            f"✅ 换绑成功！\n"
            f"游戏 ID：{matched}\n"
            f"旧 QQ：{old_qq} → 新 QQ：{new_qq}\n"
            f"（游戏内白名单保持不变，新 QQ 当前绑定 {len(new_bound)}/{max_binds}）"
        )

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_group_increase_welcome(self, event: AstrMessageEvent):
        """新成员入群欢迎引导（仅对已绑定提醒的群生效）"""
        raw_msg = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if not isinstance(raw_msg, dict):
            return
        if raw_msg.get("post_type") != "notice" or raw_msg.get("notice_type") != "group_increase":
            return

        gid = str(event.get_group_id() or raw_msg.get("group_id") or "").strip()
        groups = self._get_notify_groups()
        if not gid or gid not in groups:
            return

        new_uid = str(raw_msg.get("user_id") or "").strip()
        if not new_uid:
            return
        # 跳过机器人自己入群
        self_id = str(raw_msg.get("self_id") or "").strip()
        if self_id and new_uid == self_id:
            return

        try:
            session = MessageSession(
                platform_name=self._platform_id(),
                message_type=MessageType.GROUP_MESSAGE,
                session_id=gid,
            )
            chain = MessageChain([At(qq=new_uid), Plain(WELCOME_TEXT)])
            await self.context.send_message(session, chain)
            logger.info(f"[mc_status] 已向群 {gid} 的新成员 {new_uid} 发送入群引导")
        except Exception as e:
            logger.warning(f"[mc_status] 发送入群引导失败 ({gid}/{new_uid}): {e}")

    @filter.regex(r"^[1-3]$")
    async def on_select_bound_player(self, event: AstrMessageEvent):
        """当用户绑定多个 ID 后，回复 1~3 查询对应玩家信息"""
        user_id = str(event.get_sender_id() or "").strip()
        origin = str(getattr(event, "unified_msg_origin", "") or "")
        key = (user_id, origin)
        pending = self._pending_select.get(key)
        if not pending:
            return
        expire_ts, bound = pending
        if time.time() > expire_ts:
            self._pending_select.pop(key, None)
            return

        choice = (event.message_str or "").strip()
        if not choice.isdigit():
            return
        idx = int(choice) - 1
        if idx < 0 or idx >= len(bound):
            return

        self._pending_select.pop(key, None)
        target_id = bound[idx]
        try:
            yield event.plain_result(await self._query_player_text(target_id))
        except Exception as e:
            yield event.plain_result(f"查询玩家失败：{e}")

    @filter.command("绑定进服提醒")
    async def cmd_bind_group(self, event: AstrMessageEvent):
        """将当前 QQ 群加入进服提醒与入群欢迎列表"""
        gid = str(event.get_group_id() or "").strip()
        if not gid:
            yield event.plain_result("请在需要接收提醒的 QQ 群内发送 /绑定进服提醒")
            return
        groups = self._get_notify_groups()
        if gid not in groups:
            groups.append(gid)
            self._save_notify_groups(groups)
            yield event.plain_result(f"已绑定本群（{gid}）接收玩家进服提醒与入群欢迎。")
        else:
            yield event.plain_result(f"本群（{gid}）已经在提醒列表中了。")

    @filter.command("解绑进服提醒")
    async def cmd_unbind_group(self, event: AstrMessageEvent):
        """将当前 QQ 群移出进服提醒与入群欢迎列表"""
        gid = str(event.get_group_id() or "").strip()
        if not gid:
            yield event.plain_result("请在 QQ 群内发送 /解绑进服提醒")
            return
        groups = self._get_notify_groups()
        if gid in groups:
            groups.remove(gid)
            self._save_notify_groups(groups)
            yield event.plain_result(f"已取消本群（{gid}）的玩家进服提醒与入群欢迎。")
        else:
            yield event.plain_result(f"本群（{gid}）当前不在提醒列表中。")

    def _keyword_reply_enabled(self) -> bool:
        val = self.config.get("enable_whitelist_keyword_reply", True)
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() not in {"false", "0", "no", "off"}

    def _get_whitelist_keywords(self) -> list[str]:
        raw = str(self.config.get("whitelist_keywords", DEFAULT_WHITELIST_KEYWORDS)).replace("，", ",")
        kws: list[str] = []
        for item in raw.split(","):
            k = item.strip().lower()
            if k and k not in kws:
                kws.append(k)
        return kws

    def _keyword_cooldown(self) -> int:
        try:
            return max(0, int(self.config.get("keyword_cooldown_seconds", 60)))
        except (TypeError, ValueError):
            return 60

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_whitelist_keyword(self, event: AstrMessageEvent):
        """识别白名单相关关键词，自动提示绑定指令（带冷却防刷屏）"""
        if not self._keyword_reply_enabled():
            return

        # 仅处理普通文本消息，忽略 notice / request 事件
        raw_msg = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if isinstance(raw_msg, dict):
            post_type = raw_msg.get("post_type")
            if post_type and post_type != "message":
                return
            self_id = str(raw_msg.get("self_id") or "").strip()
            sender_id = str(event.get_sender_id() or "").strip()
            if self_id and sender_id == self_id:
                return

        text = (event.message_str or "").strip()
        if not text or text.startswith("/"):
            return

        text_low = text.lower()
        keywords = self._get_whitelist_keywords()
        if not any(kw in text_low for kw in keywords):
            return

        origin = str(getattr(event, "unified_msg_origin", "") or event.get_group_id() or event.get_sender_id() or "")
        cooldown = self._keyword_cooldown()
        now = time.time()
        last_ts = self._last_keyword_reply_ts.get(origin, 0.0)
        if cooldown > 0 and (now - last_ts) < cooldown:
            return
        self._last_keyword_reply_ts[origin] = now

        reply_body = WHITELIST_HELP_TEXT.format(max_binds=self._max_binds())
        gid = str(event.get_group_id() or "").strip()
        uid = str(event.get_sender_id() or "").strip()
        if gid and uid:
            yield event.chain_result([At(qq=uid), Plain(reply_body)])
        else:
            yield event.plain_result(reply_body.lstrip())

