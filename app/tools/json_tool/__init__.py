"""JSON agent: ask questions about JSON data with any LLM.

The agent core is five files and needs only pydantic:

1. ``json_agent_data.py``    - values, paths, schema, datasets (the data layer).
2. ``json_agent_tools.py``   - the nine tools the LLM can call, and the toolbox.
3. ``json_agent_llm.py``     - LLM adapters, rate limiting, run measurements.
4. ``json_agent_core.py``    - the loop: phases, compaction, delegation, result.
5. ``json_agent_prompts.py`` - every word that is sent to the model.

Example::

    from research.json_agent_module import create_json_agent

    agent = create_json_agent(llm=llm, data=clients, verbose=True)
    result = agent.run("What is the total equity value of C1001?")
    print(result.response)
"""

from .json_agent_core import (
    JsonAgent,
    JsonAgentConfig,
    JsonAgentResult,
    RateLimiter,
    create_json_agent,
    run_json_agent,
)
from .json_agent_llm import (
    AnthropicClientAdapter,
    CallableAdapter,
    LlmAdapter,
    LlmError,
    TextLlmAdapter,
    from_anthropic,
    from_langchain,
    to_anthropic,
    to_langchain,
    verify_llm,
)
from .json_agent_tools import ToolBox
from .json_agent_data import ToolResult, prepare_data

__all__ = [
    "JsonAgent",
    "JsonAgentConfig",
    "JsonAgentResult",
    "RateLimiter",
    "ToolBox",
    "ToolResult",
    "create_json_agent",
    "run_json_agent",
    "prepare_data",
    # Bringing your own LLM.
    "verify_llm",
    "LlmAdapter",
    "LlmError",
    "AnthropicClientAdapter",
    "CallableAdapter",
    "TextLlmAdapter",
    "to_anthropic",
    "from_anthropic",
    "to_langchain",
    "from_langchain",
]
