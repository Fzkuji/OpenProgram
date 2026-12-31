"""Where the tools of a Bedrock request are marked for the prompt cache."""
from __future__ import annotations

from openprogram.models.providers.adapters.amazon_bedrock.amazon_bedrock import _convert_tool_config_bedrock
from openprogram.models.providers.types import Model, ModelCost, Tool


def test_wave25d_bedrock_tool_config_prompt_cache_checkpoint() -> None:
    """_convert_tool_config_bedrock appends cachePoint on Claude Bedrock models according to retention."""
    tools = [
        Tool(
            name="read_file",
            description="Read a file from disk",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        )
    ]
    claude_model = Model(
        id="anthropic.claude-sonnet-4-20250514-v1:0",
        name="Claude Sonnet 4",
        api="amazon-bedrock",
        provider="amazon-bedrock",
        base_url="",
        cost=ModelCost(input=3.0, output=15.0, cache_read=0.3, cache_write=3.75),
    )
    titan_model = Model(
        id="amazon.titan-text-express-v1",
        name="Titan Express",
        api="amazon-bedrock",
        provider="amazon-bedrock",
        base_url="",
    )

    cfg_short = _convert_tool_config_bedrock(tools, "auto", claude_model, cache_retention="short")
    assert cfg_short is not None
    assert cfg_short["tools"][-1] == {"cachePoint": {"type": "default"}}
    assert cfg_short["tools"][0]["toolSpec"]["name"] == "read_file"

    cfg_long = _convert_tool_config_bedrock(tools, "auto", claude_model, cache_retention="long")
    assert cfg_long is not None
    assert cfg_long["tools"][-1] == {"cachePoint": {"type": "default", "ttl": "ONE_HOUR"}}

    cfg_none = _convert_tool_config_bedrock(tools, "auto", claude_model, cache_retention="none")
    assert cfg_none is not None
    assert len(cfg_none["tools"]) == 1
    assert "cachePoint" not in cfg_none["tools"][-1]

    cfg_titan = _convert_tool_config_bedrock(tools, "auto", titan_model, cache_retention="short")
    assert cfg_titan is not None
    assert len(cfg_titan["tools"]) == 1
    assert "cachePoint" not in cfg_titan["tools"][-1]
