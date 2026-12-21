"""Currency conversion at the European Central Bank's daily rates, from Frankfurter (free, no key)."""

import asyncio
from datetime import date

from plugins_func.functions._shared import MAX_S, italian_date, web_client
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

CONVERT_CURRENCY_DESC = {
    "type": "function",
    "function": {
        "name": "convert_currency",
        "description": "Cambio tra due valute: \"quanto sono 50 dollari in euro?\".",
        "parameters": {
            "type": "object",
            "properties": {
                "amount": {"type": "number", "description": "Somma da convertire"},
                "from_currency": {"type": "string", "description": "Codice ISO, per esempio USD"},
                "to_currency": {"type": "string", "description": "Codice ISO; EUR se non lo dice"},
            },
            "required": ["amount", "from_currency"],
        },
    },
}


@register_function("convert_currency", CONVERT_CURRENCY_DESC, ToolType.SYSTEM_CTL)
async def convert_currency(conn: "ConnectionHandler", amount: float = 1, from_currency: str = "USD",
                           to_currency: str = "EUR"):
    source, target = from_currency.upper(), (to_currency or "EUR").upper()
    try:
        async with web_client() as client:
            response = await asyncio.wait_for(client.get(
                "https://api.frankfurter.dev/v1/latest",
                params={"amount": amount, "base": source, "symbols": target}), MAX_S)
        found = response.raise_for_status().json()
        day = italian_date(date.fromisoformat(found["date"]))
        text = f"{amount} {source} = {found['rates'][target]} {target} (cambio BCE del {day})"
    except Exception as e:
        conn.logger.bind(tag=__name__).error(f"Frankfurter, {amount} {source} in {target}: {e!r}")
        text = f"Non trovo il cambio da {source} a {target} in questo momento."
    return ActionResponse(Action.REQLLM, text, None)
