"""Actual budgeted Deep Agents graph across queue claims and worker restart."""
import importlib.util
import unittest

if importlib.util.find_spec("deepagents") is None:
    raise unittest.SkipTest("install optional agent dependencies")

from langchain_core.messages import AIMessage
from harness_core.execution import RunPolicy
from harness_core.adapters.deep_agents import BudgetedDeepHarnessAgent
from harness_service.queue import ServiceProfile, SQLiteTaskQueue
from harness_service.worker import AdapterCatalog, Worker
from test_deep_agent import model
import test_service as fixtures


class GraphServiceTest(unittest.TestCase):
    setUp=fixtures.ServiceTest.setUp
    token=fixtures.ServiceTest.token
    spec=fixtures.ServiceTest.spec

    def test_real_graph_worker_recovery_before_park_and_resume(self):
        profile=ServiceProfile("graph",RunPolicy(route="graph-offline",adapter="deep-agents"),
                               "worker","reviewer",("alpha",))
        queue=SQLiteTaskQueue(self.plane,[profile])
        payload={**self.spec("quant"),"profile":"graph"}
        task=queue.submit(self.token("requester"),"graph-job",payload)
        # Simulate process loss after a real graph checkpoint paused, before queue settlement.
        lease=queue.claim(self.token("worker"))
        agent=BudgetedDeepHarnessAgent(queue.session(self.token("worker")),self.db.with_name("graph.sqlite"),
            model(AIMessage(content="",tool_calls=[{"name":"quant_metrics","args":{"arguments":{}},
                                                   "id":"q-call","type":"tool_call"}])),lease.policy)
        self.assertEqual(agent.start(task["id"]).status,"waiting_approval")
        self.assertEqual(queue.get(self.token("requester"),task["id"])["queue"],"claimed")
        queue.recover_claim("alpha",task["id"],confirmed_stopped=True)
        # Worker inspects checkpoint without another model invocation, then parks.
        catalog=AdapterCatalog()
        catalog.register("graph-offline","deep-agents",lambda s,p,t: BudgetedDeepHarnessAgent(
            s,self.db.with_name("graph.sqlite"),model(AIMessage(content="Reviewed graph completed")),p))
        self.assertTrue(Worker(queue,self.token("worker"),catalog).run_once())
        self.assertEqual(queue.get(self.token("requester"),task["id"])["queue"],"parked")
        pending=queue.pending(self.token("reviewer"),task["id"])
        self.assertEqual(pending["call_id"],"q-call")
        queue.review(self.token("reviewer"),task["id"],pending["call_id"],pending["binding"],True)
        self.assertTrue(Worker(queue,self.token("worker"),catalog).run_once())
        done=queue.get(self.token("requester"),task["id"])
        self.assertEqual((done["status"],done["calls_used"]),("succeeded",1))
        self.assertEqual(queue.execution(self.token("requester"),task["id"])["usage"]["model_calls"],2)
        self.assertAlmostEqual(queue.result(self.token("requester"),task["id"],"q-call")["total_return"],.1)
