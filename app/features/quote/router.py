"""Quote endpoint definitions.

Provides the /quote/{symbol} endpoint for fetching latest market data.
"""

import asyncio
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from ...clients.interface import YFinanceClientInterface
from ...common.validation import SymbolParam
from ...dependencies import get_settings, get_yfinance_client
from ...settings import Settings
from ...utils.helpers import normalize_symbol
from ...utils.logger import logger
from .models import QuoteResponse, SymbolErrorModel
from .service import fetch_quote

router = APIRouter()


@router.get(
    "/{symbol}",
    response_model=QuoteResponse,
    response_model_exclude_none=True,
    summary="Get latest quote for a symbol",
    description="Returns the latest market quote for the given ticker symbol.",
    operation_id="getQuoteBySymbol",
    responses={
        200: {
            "description": "Successful Response",
            "content": {
                "application/json": {
                    "example": {
                        "symbol": "AAPL",
                        "current_price": 150.0,
                        "previous_close": 148.0,
                        "open_price": 149.0,
                        "high": 151.0,
                        "low": 147.5,
                        "volume": 1000000,
                    }
                }
            },
        },
        404: {"description": "No quote data found for symbol"},
        422: {"description": "Validation error (invalid symbol format)"},
        499: {"description": "Request cancelled by client"},
        500: {"description": "Internal server error"},
        502: {"description": "Bad gateway"},
        503: {"description": "Upstream timeout"},
    },
)
async def get_quote(
    symbol: SymbolParam,
    client: Annotated[YFinanceClientInterface, Depends(get_yfinance_client)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> QuoteResponse:
    """Get the latest market quote for a given ticker symbol."""
    return await fetch_quote(symbol, client)


@router.get(
    "",
    response_model=dict[str, QuoteResponse | SymbolErrorModel],
    response_model_exclude_none=True,
    summary="Get latest quotes for multiple symbols",
    description="Accepts a CSV `symbols` query parameter and returns a map of symbol -> quote or error.",  # noqa E501
    operation_id="getQuotesBulk",
)
async def get_quotes(
    symbols: Annotated[str, Query(..., description="Comma-separated list of ticker symbols")],
    client: Annotated[YFinanceClientInterface, Depends(get_yfinance_client)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, QuoteResponse | SymbolErrorModel]:
    """Fetch latest quotes for multiple symbols in a single request.

    Behaviour:
    - Returns a mapping of SYMBOL -> QuoteResponse JSON for successful fetches.
    - For symbols that fail to fetch, the value will be an object with `error` and `status_code`.
    - The route returns HTTP 200 regardless of per-symbol failures; individual failures are reported
    per-symbol.
    """
    # Early guard for empty/whitespace-only param
    if not symbols or not symbols.strip():
        raise HTTPException(status_code=400, detail="Empty symbols list")

    # Parse CSV and normalize
    requested: list[str] = list(
        dict.fromkeys(normalize_symbol(s) for s in symbols.split(",") if s.strip())
    )
    if not requested:
        # catches inputs like ",,," or entries that are all whitespace
        raise HTTPException(status_code=400, detail="Empty symbols list")

    # Cap concurrency to avoid overwhelming upstream or local resources
    concurrency = min(len(requested), settings.max_bulk_concurrency)
    semaphore = asyncio.BoundedSemaphore(concurrency)

    async def _fetch(sym: str) -> tuple[str, QuoteResponse | SymbolErrorModel]:
        async with semaphore:
            try:
                result = await fetch_quote(sym, client)
                return sym, result
            except HTTPException as exc:
                detail = exc.detail
                if isinstance(detail, (str, int, float, bool)):
                    error = str(detail)
                else:
                    try:
                        error = json.dumps(detail, default=str)
                    except (TypeError, ValueError):
                        error = str(detail)

                return sym, SymbolErrorModel(error=error, status_code=exc.status_code)
            except Exception:
                logger.exception("quote.bulk.fetch.failed", extra={"symbol": sym})
                return sym, SymbolErrorModel(
                    error="Unexpected error fetching quote",
                    status_code=500,
                )

    tasks = [_fetch(s) for s in requested]
    results = await asyncio.gather(*tasks)

    return dict(results)
