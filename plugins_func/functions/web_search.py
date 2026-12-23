import httpx
from config.logger import setup_logging
from plugins_func.register import (
    register_function,
    ToolType,
    ActionResponse,
    Action,
)
from plugins_func.functions._shared import web_client
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

WEB_SEARCH_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "Search the web, for recent facts or things you do not know.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "What to search for",
                }
            },
            "required": ["query"],
        },
    },
}


async def _search_tavily(api_key: str, query: str, max_results: int) -> str:
    async with web_client(8) as client:
        response = await client.post(
            "https://api.tavily.com/search", headers={"Authorization": f"Bearer {api_key}"},
            json={"query": query, "max_results": max_results, "include_answer": "advanced",
                  "search_depth": "basic"})  # 1 credit instead of 2: 1000 free searches a month
    response.raise_for_status()
    data = response.json()
    if not data.get("results"):
        return "The web search found nothing."
    return f"Web search result: {data.get('answer', '')}"


@register_function("web_search", WEB_SEARCH_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def web_search(conn: "ConnectionHandler", query: str = None):
    if not query:
        return ActionResponse(Action.REQLLM, "Ask the user what to search for.", None)

    settings = conn.config.get("plugins", {}).get("web_search", {})
    if not settings.get("api_key"):
        return ActionResponse(
            Action.REQLLM,
            "Web search is not set up: the API key is missing.",
            None,
        )

    try:
        result = await _search_tavily(settings["api_key"], query, int(settings.get("max_results", 3)))
    except httpx.TimeoutException:
        logger.bind(tag=TAG).error("Web search: no answer in time")
        result = "The web search took too long. Say so and answer from what you know."
    except Exception as e:
        logger.bind(tag=TAG).error(f"Web search failed: {e}")
        result = "The web search failed. Say so and answer from what you know."

    return ActionResponse(Action.REQLLM, result, None)
