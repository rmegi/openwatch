from .base import Engine, EngineContext, EngineOutcome, PRInfo
from .claude import ClaudeEngine
from .codex import CodexEngine

ENGINES: dict[str, type[Engine]] = {"codex": CodexEngine, "claude": ClaudeEngine}


def get_engine(name: str) -> Engine:
    try:
        return ENGINES[name]()
    except KeyError:
        raise ValueError(f"unknown engine {name!r}; choose from {', '.join(ENGINES)}") from None


__all__ = ["ENGINES", "Engine", "EngineContext", "EngineOutcome", "PRInfo", "get_engine"]
