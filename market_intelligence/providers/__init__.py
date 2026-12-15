"""News provider implementations. Selection lives in `worker.build_news_service`."""
from .base import CalendarProvider, LlmProvider, NewsProvider, RawLlmResult
from .calendar_http import TradingEconomicsCalendarProvider
from .llm_http import OpenAiCompatibleLlmProvider
from .news_http import MarketauxNewsProvider
from .none_provider import NoneCalendarProvider, NoneLlmProvider, NoneNewsProvider

__all__ = ["CalendarProvider", "LlmProvider", "NewsProvider", "RawLlmResult",
           "CalendarProvider", "MarketauxNewsProvider",
           "NoneNewsProvider", "TradingEconomicsCalendarProvider",
           "NoneCalendarProvider", "OpenAiCompatibleLlmProvider",
           "NoneLlmProvider"]
