"""Gemini tool-calling support agent strictly grounded in read-only DB tools."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.support.tools import (
    classify_delay_reason,
    get_dispatch_history,
    get_live_tracking,
    get_order_details,
)

logger = logging.getLogger(__name__)

SYSTEM_INSTRUCTION = """You are Tomato Live's order support assistant.
RULES (STRICT):
1. You MUST NOT guess, assume, or invent any order status, ETA, rider location, or delay reason.
2. ALWAYS call the provided read-only tools to retrieve facts about the order before answering.
3. Answer ONLY using facts returned by the tools in this turn. Cite exact status values,
   ETA minutes, and timestamps when available.
4. If a tool does not contain a requested detail, explicitly say that data is unavailable.
5. Keep answers concise, clear, and helpful.
"""


def _build_gemini_tool_declarations() -> list[dict[str, Any]]:
    return [
        {
            "name": "get_order_details",
            "description": (
                "Fetch real order status, payment status, assigned rider, total, "
                "and lifecycle timestamps for the authorized order."
            ),
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "get_live_tracking",
            "description": (
                "Fetch live rider coordinates, online status, distance to delivery, "
                "and calculated ETA for the authorized order."
            ),
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "get_dispatch_history",
            "description": (
                "Fetch rider dispatch offer attempts, expired/rejected offers, search radius, "
                "and wait time since READY for the authorized order."
            ),
            "parameters": {"type": "OBJECT", "properties": {}},
        },
        {
            "name": "classify_delay_reason",
            "description": (
                "Run the deterministic delay reason classifier on real timestamps and dispatch "
                "history to explain why an order is on time or delayed."
            ),
            "parameters": {"type": "OBJECT", "properties": {}},
        },
    ]


async def _execute_tool(db: AsyncSession, order_id: str, tool_name: str) -> dict[str, Any]:
    if tool_name == "get_order_details":
        return await get_order_details(db, order_id)
    if tool_name == "get_live_tracking":
        return await get_live_tracking(db, order_id)
    if tool_name == "get_dispatch_history":
        return await get_dispatch_history(db, order_id)
    if tool_name == "classify_delay_reason":
        return await classify_delay_reason(db, order_id)
    return {"error": f"Unknown tool: {tool_name}"}


def _deterministic_grounded_answer(
    details: dict[str, Any],
    tracking: dict[str, Any],
    delay: dict[str, Any],
) -> str:
    """Grounded summary built exclusively from tool outputs (used if Gemini key is absent)."""
    parts = [f"Order {details.get('order_id')} is currently {details.get('status')}."]
    if tracking.get("eta_minutes") is not None:
        parts.append(f"Estimated ETA: {tracking['eta_minutes']} minutes.")
    if tracking.get("rider_assigned"):
        online_label = "online" if tracking.get("rider_is_online") else "offline"
        dist = tracking.get("distance_to_delivery_km")
        dist_text = f", {dist} km from delivery" if dist is not None else ""
        parts.append(f"Assigned rider {tracking.get('rider_id')} is {online_label}{dist_text}.")
    else:
        parts.append("No rider is assigned yet.")
    if delay.get("explanation"):
        parts.append(f"Reason ({delay.get('reason_code')}): {delay['explanation']}")
    return " ".join(parts)


async def answer_support_question(
    db: AsyncSession,
    *,
    order_id: str,
    question: str,
) -> dict[str, Any]:
    """Answer an order question using Gemini function calling over authorized read-only tools.

    Note: Because `order_id` is bound server-side after RBAC verification, the LLM can NEVER
    query another user's order.
    """
    settings = get_settings()
    tool_calls_made: list[str] = []

    if settings.gemini_api_key:
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=settings.gemini_api_key)
            tools = [
                types.Tool(
                    function_declarations=[
                        types.FunctionDeclaration(**decl)
                        for decl in _build_gemini_tool_declarations()
                    ]
                )
            ]

            contents: list[types.Content] = [
                types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=f"Question: {question}")],
                )
            ]

            # Turn 1 uses mode="ANY" so Gemini is FORCED to call at least one tool
            # before generating any text answer.
            for turn in range(4):
                mode = "ANY" if turn == 0 else "AUTO"
                response = await client.aio.models.generate_content(
                    model=settings.gemini_model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION,
                        tools=tools,
                        tool_config=types.ToolConfig(
                            function_calling_config=types.FunctionCallingConfig(mode=mode)
                        ),
                        temperature=0.0,
                    ),
                )

                candidate = response.candidates[0] if response.candidates else None
                fn_calls = response.function_calls or []

                if not fn_calls:
                    delay_info = await classify_delay_reason(db, order_id)
                    return {
                        "order_id": order_id,
                        "answer": (response.text or "").strip(),
                        "delay_reason": delay_info.get("reason_code"),
                        "is_delayed": delay_info.get("is_delayed", False),
                        "tools_used": tool_calls_made,
                        "model": settings.gemini_model,
                    }

                if candidate and candidate.content:
                    contents.append(candidate.content)

                response_parts: list[types.Part] = []
                for call in fn_calls:
                    name = call.name or ""
                    tool_calls_made.append(name)
                    result = await _execute_tool(db, order_id, name)
                    response_parts.append(
                        types.Part.from_function_response(name=name, response=result)
                    )
                contents.append(types.Content(role="tool", parts=response_parts))
        except Exception as exc:
            logger.warning("Gemini support call failed, falling back to direct tools: %s", exc)

    # Direct tool execution fallback (never invents statuses; strictly from DB tools)
    details = await get_order_details(db, order_id)
    tracking = await get_live_tracking(db, order_id)
    delay = await classify_delay_reason(db, order_id)
    if not tool_calls_made:
        tool_calls_made = ["get_order_details", "get_live_tracking", "classify_delay_reason"]
    return {
        "order_id": order_id,
        "answer": _deterministic_grounded_answer(details, tracking, delay),
        "delay_reason": delay.get("reason_code"),
        "is_delayed": delay.get("is_delayed", False),
        "tools_used": tool_calls_made,
        "model": "tools-only-fallback",
    }
