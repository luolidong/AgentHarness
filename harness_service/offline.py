"""Domain-neutral deterministic provider for offline reference deployments."""
from harness_core.adapters.structured import StructuredAgent
from harness_core.execution import ModelReply

ROUTE = "offline-demo-v1"

class OfflineProvider:
    route = ROUTE

    def generate(self, request, *, max_output_tokens):
        if not request["plan"]:
            return ModelReply({"kind":"plan","steps":["Inspect authorized fixture"]})
        if request["plan"][0]["status"]=="pending":
            for tool in request["tools"]:
                if not any(field.get("required",True) for field in tool["fields"]):
                    return ModelReply({"kind":"tool","step":1,"tool":tool["name"],"arguments":{}})
            return ModelReply({"kind":"final","answer":"No zero-argument authorized tool available."})
        state=request["plan"][0]["status"]
        return ModelReply({"kind":"final","answer":"Approved analysis completed; see result."
                            if state=="succeeded" else "Tool was rejected or failed; no successful analysis."})


def offline_adapter(session, policy, task_id):
    return StructuredAgent(session,policy,OfflineProvider())
