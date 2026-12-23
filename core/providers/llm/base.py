from abc import ABC, abstractmethod


class LLMProviderBase(ABC):
    @abstractmethod
    def response(self, session_id, dialogue):
        """Yields the pieces of the answer."""

    @abstractmethod
    def response_with_functions(self, session_id, dialogue, functions=None):
        """Yields (text, tool calls), as they arrive."""
