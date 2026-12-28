"""Optional bridge: a host-selected LangChain chat model as a structured provider.

No vendor client is created implicitly, and no credential is supplied through
the model request. The model must support JSON-only text and max_tokens.
"""
import json

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from harness_core.contracts import encode
from harness_core.execution import ModelReply


class LangChainJsonProvider:
    def __init__(self, route, model):
        if model is None:
            raise ValueError("host-selected chat model required")
        self.route, self.model = route, model

    def generate(self, request, *, max_output_tokens):
        trusted = {key: request[key] for key in ("instruction", "plugin_instructions", "skill")}
        data = {key: value for key, value in request.items() if key not in trusted}
        response = self.model.invoke([SystemMessage(content=encode(trusted, 1000000)),
                                      HumanMessage(content=encode(data, 1000000))],
                                     max_tokens=max_output_tokens)
        if not isinstance(response, AIMessage) or response.tool_calls or not isinstance(response.content, str):
            raise ValueError("expected JSON text response")
        action = json.loads(response.content)
        if not isinstance(action, dict):
            raise ValueError("JSON object required")
        usage = response.usage_metadata or {}
        return ModelReply(action, usage.get("input_tokens"), usage.get("output_tokens"))
