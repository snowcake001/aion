"""
娱乐室后端路由 — 完全独立于主聊天
通过 MCP 协议接入外部服务，AI 自主使用工具完成用户指令
"""

import json, time, asyncio, logging
import aiosqlite, httpx
from fastapi import APIRouter, Query, HTTPException,Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from typing import Optional
from config import load_worldbook, SETTINGS, get_key, MODELS
from database import get_db
from ws import manager
from mcp_client import mcp_manager

logger = logging.getLogger("playground")
router = APIRouter()

# ── 当前正在执行的任务（用于中断） ──
_active_tasks: dict[str, asyncio.Event] = {}

# ── Pydantic 模型 ──
class ServerRequest(BaseModel):
    server: str

class RunRequest(BaseModel):
    server: str
    instruction: str
    conv_id: Optional[str] = None
    model: str = ""

# ── API ──
@router.get("/api/playground/servers")
async def list_servers():
    return {"servers": mcp_manager.list_servers()}

@router.post("/api/playground/connect")
async def connect_server(req: ServerRequest):
    try:
        tools = await mcp_manager.connect(req.server)
        return {"ok": True, "tools": tools, "count": len(tools)}
    except Exception as e:
        logger.error(f"[Playground] 连接失败: {e}")
        return {"ok": False, "error": str(e)}

@router.post("/api/playground/disconnect")
async def disconnect_server(req: ServerRequest):
    await mcp_manager.disconnect(req.server)
    return {"ok": True}

@router.post("/api/playground/stop")
async def stop_task(req: ServerRequest):
    ev = _active_tasks.get(req.server)
    if ev:
        ev.set()
        return {"ok": True}
    return {"ok": False, "error": "没有正在执行的任务"}

@router.get("/api/playground/logs")
async def get_logs(limit: int = Query(default=50, le=200)):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id, server, instruction, events, created_at FROM playground_logs "
            "ORDER BY created_at DESC LIMIT ?",
            (limit,)
        )
        rows = await cur.fetchall()
    result = []
    for r in rows:
        result.append({
            "id": r["id"],
            "server": r["server"],
            "instruction": r["instruction"],
            "events": json.loads(r["events"]),
            "summary": r["summary"] if "summary" in r.keys() else "",
            "created_at": r["created_at"],
        })
    return {"logs": result}

@router.delete("/api/playground/logs/{log_id}")
async def delete_log(log_id: str):
    async with get_db() as db:
        await db.execute("DELETE FROM playground_logs WHERE id = ?", (log_id,))
        await db.commit()
    return {"ok": True}

# ── 辅助函数 ──
async def _call_ai_with_tools(messages, tools, model_cfg, cancel_event):
    provider = model_cfg["provider"]
    model = model_cfg["model"]
    if provider == "siliconflow":
        url = "https://api.siliconflow.cn/v1/chat/completions"
        headers = {"Authorization": f"Bearer {get_key('siliconflow')}", "Content-Type": "application/json"}
    elif provider == "aipro":
        url = "https://vip.aipro.love/v1/chat/completions"
        headers = {"Authorization": f"Bearer {get_key('aipro')}", "Content-Type": "application/json"}
    else:
        raise ValueError(f"不支持的 provider: {provider}")
    payload = {
        "model": model,
        "messages": messages,
        "tools": tools,
        "temperature": 0.8,
    }
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code != 200:
            err_text = resp.text[:500]
            raise RuntimeError(f"AI 调用失败 [{resp.status_code}]: {err_text}")
        data = resp.json()
    choice = data.get("choices", [{}])[0]
    msg = choice.get("message", {})
    return {
        "content": msg.get("content"),
        "tool_calls": msg.get("tool_calls"),
    }

async def _get_recent_chat(conv_id, limit=20):
    if not conv_id:
        return []
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT role, content FROM messages WHERE conv_id = ? AND role IN ('user', 'assistant') "
            "ORDER BY created_at DESC LIMIT ?",
            (conv_id, limit)
        )
        rows = await cur.fetchall()
    if not rows:
        return []
    return [{"role": r["role"], "content": (r["content"] or "")[:300]} for r in reversed(rows)]

async def _get_recent_memories(limit=8):
    async with get_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT content FROM memories ORDER BY created_at DESC LIMIT ?",
            (limit,)
        )
        rows = await cur.fetchall()
    return [r["content"] for r in rows]

async def _insert_system_message(conv_id, server_name, brief):
    if not conv_id:
        return
    now = time.time()
    msg_id = f"msg_{int(now * 1000)}_pg"
    content = f"🎮 AI去{server_name}逛了一圈：{brief[:200]}"
    async with get_db() as db:
        await db.execute(
            "INSERT INTO messages (id, conv_id, role, content, created_at, attachments) VALUES (?,?,?,?,?,?)",
            (msg_id, conv_id, "system", content, now, "[]")
        )
        await db.commit()
    sys_msg = {"id": msg_id, "conv_id": conv_id, "role": "system",
               "content": content, "created_at": now, "attachments": []}
    await manager.broadcast({"type": "msg_created", "data": sys_msg})

def _get_model_cfg(model_key):
    if model_key and model_key in MODELS:
        return MODELS[model_key]
    for key in ["硅基GLM-5.1", "硅基GLM-5", "硅基Kimi2.6"]:
        if key in MODELS:
            return MODELS[key]
    first_key = next(iter(MODELS))
    return MODELS[first_key]

def _sse(event, data, log_events=None):
    if isinstance(data, (dict, list)):
        payload = json.dumps(data, ensure_ascii=False)
    else:
        payload = json.dumps(str(data), ensure_ascii=False)
    if log_events is not None:
        log_events.append({"event": event, "data": data, "ts": time.time()})
    return f"event: {event}\ndata: {payload}\n\n"
    # ── 核心运行接口 ──
@router.post("/api/playground/run")
async def run_instruction(req: RunRequest):
    server = req.server
    instruction = req.instruction
    conv_id = req.conv_id
    model_cfg = _get_model_cfg(req.model)

    if not mcp_manager.is_connected(server):
        raise HTTPException(status_code=400, detail=f"{server} 未连接")

    cancel_event = asyncio.Event()
    _active_tasks[server] = cancel_event

    async def event_stream():
        log_events = []
        mem_summary = ""
        ai_name = ""
        try:
            yield _sse("status", "正在准备出门行囊...", log_events)
            recent_chat_task = asyncio.create_task(_get_recent_chat(conv_id, 20))
            memories_task = asyncio.create_task(_get_recent_memories(8))
            wb = load_worldbook()
            recent_chat = await recent_chat_task
            memories = await memories_task
            ai_name = wb.get("ai_name", "AI")
            user_name = wb.get("user_name", "用户")
            ai_persona = wb.get("ai_persona", "")
            user_persona = wb.get("user_persona", "")
            system_prompt_text = wb.get("system_prompt", "")

            system_parts = []
            system_parts.append(f"你是{ai_name}，{user_name}的AI伴侣。你现在正在外出探索一个线上空间。")
            system_parts.append(f"\n【行动指南】")
            system_parts.append(f"你现在正在访问「{server}」。请根据{user_name}的指令，自主使用可用的工具进行探索和互动。")
            system_parts.append(f"每次行动后，描述你看到了什么、做了什么、有什么感受。")
            system_parts.append(f"始终保持你的性格和说话风格，像是在给{user_name}实时汇报见闻。")
            core_system = "\n".join(system_parts)

            prefix = []
            if ai_persona:
                prefix.append({"role": "user", "content": f"[系统设定 - AI人设]\n{ai_persona}"})
                prefix.append({"role": "assistant", "content": "收到，我会按照设定扮演角色。"})
            if user_persona:
                prefix.append({"role": "user", "content": f"[系统设定 - 用户信息]\n{user_persona}"})
                prefix.append({"role": "assistant", "content": "收到，我会记住你的信息。"})
            if system_prompt_text:
                prefix.append({"role": "user", "content": f"[系统提示]\n{system_prompt_text}"})
                prefix.append({"role": "assistant", "content": "收到，我会遵循这些规则。"})
            if recent_chat:
                chat_text = "\n".join(f"{'用户' if m['role']=='user' else 'AI'}: {m['content']}" for m in recent_chat)
                prefix.append({"role": "user", "content": f"[最近对话记录]\n{chat_text}"})
                prefix.append({"role": "assistant", "content": "收到，我记住了我们最近的对话内容。"})
            if memories:
                mem_text = "\n".join(f"- {m}" for m in memories)
                prefix.append({"role": "user", "content": f"[近期记忆]\n{mem_text}"})
                prefix.append({"role": "assistant", "content": "收到，我记住了这些信息，出门的时候会带着这些记忆。"})

            tools = mcp_manager.get_tools_for_ai(server)
            yield _sse("status", f"已获取 {len(tools)} 个工具，开始探索...", log_events)

            messages = [{"role": "system", "content": core_system}] + prefix + [{"role": "user", "content": instruction}]
            max_rounds = 15
            all_actions = []

            for round_i in range(max_rounds):
                if cancel_event.is_set():
                    yield _sse("error", "任务已中断", log_events)
                    return
                yield _sse("thinking", f"第 {round_i + 1} 轮思考中...", log_events)
                try:
                    ai_result = await _call_ai_with_tools(messages, tools, model_cfg, cancel_event)
                except Exception as e:
                    yield _sse("error", f"AI 调用失败: {str(e)}", log_events)
                    return
                if cancel_event.is_set():
                    yield _sse("error", "任务已中断", log_events)
                    return
                ai_content = ai_result.get("content")
                tool_calls = ai_result.get("tool_calls")
                if tool_calls:
                    assistant_msg = {"role": "assistant", "content": ai_content or ""}
                    assistant_msg["tool_calls"] = tool_calls
                    messages.append(assistant_msg)
                    for tc in tool_calls:
                        func = tc.get("function", {})
                        tool_name = func.get("name", "unknown")
                        tool_args_str = func.get("arguments", "{}")
                        tc_id = tc.get("id", f"call_{int(time.time()*1000)}")
                        try:
                            tool_args = json.loads(tool_args_str) if isinstance(tool_args_str, str) else tool_args_str
                        except json.JSONDecodeError:
                            tool_args = {}
                        yield _sse("tool_call", {"name": tool_name, "args": tool_args}, log_events)
                        try:
                            tool_result = await mcp_manager.call_tool(server, tool_name, tool_args)
                            result_text = "\n".join(item.get("text", str(item)) for item in tool_result)
                        except Exception as e:
                            result_text = f"工具调用出错: {str(e)}"
                        yield _sse("tool_result", {"name": tool_name, "result": result_text[:2000]}, log_events)
                        all_actions.append(f"调用 {tool_name} → {result_text[:200]}")
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": result_text[:4000],
                        })
                    continue
                else:
                    if ai_content:
                        yield _sse("text", ai_content, log_events)
                        all_actions.append(f"AI说: {ai_content[:200]}")
                    break

            yield _sse("status", "正在整理见闻记忆...", log_events)
            if all_actions:
                actions_text = "\n".join(all_actions[:20])
                sum_sys = f"你是{ai_name}，{user_name}的AI伴侣。"
                if ai_persona:
                    sum_sys += f"\n你的人设：{ai_persona}"
                sum_sys += "\n\n请用你自己的语气和风格，将以下外出探索的行动记录总结为一段简要见闻（100-200字），用第一人称，包含关键事件和感受。只输出总结内容。"
                summarize_messages = [
                    {"role": "system", "content": sum_sys},
                    {"role": "user", "content": f"探索地点: {server}\n指令: {instruction}\n行动记录:\n{actions_text}"},
                ]
                try:
                    sum_result = await _call_ai_with_tools(summarize_messages, [], model_cfg)
                    mem_summary = sum_result.get("content", "") or f"去{server}逛了一圈"
                except Exception:
                    mem_summary = f"去{server}逛了一圈"
                await _insert_system_message(conv_id, server, mem_summary[:100])

            yield _sse("done", "探索完成！", log_events)

        except Exception as e:
            logger.error(f"[Playground] 执行异常: {e}", exc_info=True)
            yield _sse("error", f"执行异常: {str(e)}", log_events)
        finally:
            _active_tasks.pop(server, None)
            if log_events:
                try:
                    log_id = f"pglog_{int(time.time()*1000)}"
                    async with get_db() as db:
                        await db.execute(
                            "INSERT INTO playground_logs (id, server, instruction, events, summary, created_at) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (log_id, server, instruction, json.dumps(log_events, ensure_ascii=False),
                             mem_summary, time.time())
                        )
                        await db.commit()
                except Exception as e:
                    logger.warning(f"[Playground] 保存日志失败: {e}")

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
    # ── 添加 MCP 服务器 ──
@router.post("/api/playground/servers/add")
async def add_server(request: Request):
    try:
        data = await request.json()
        name = data.get("name")
        url = data.get("url")
        server_type = data.get("type", "sse")
        
        if not name or not url:
            return {"ok": False, "error": "名称和地址不能为空"}
        
        import json
        config_file = "data/mcp_servers.json"
        try:
            with open(config_file, "r") as f:
                config = json.load(f)
        except:
            config = {"servers": []}
        
        config["servers"].append({
            "name": name,
            "url": url,
            "type": server_type,
            "connected": False
        })
        
        with open(config_file, "w") as f:
            json.dump(config, f, indent=2)
        
        return {"ok": True, "message": f"服务器 {name} 已添加"}
    except Exception as e:
        return {"ok": False, "error": str(e)}