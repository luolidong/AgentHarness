"""Real Deep Agents graph, cross-connection checkpoint and lease tests."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace

if importlib.util.find_spec("deepagents") is None:
    raise unittest.SkipTest("install optional agent dependencies")

from langchain_core.messages import AIMessage
from test_deep_agent import model
from test_leases import SQLiteLeaseTest, PostgresLeaseTest
from harness_core.execution import RunPolicy
from harness_core.adapters.deep_agents import RelationalDeepHarnessAgent
from harness_core.adapters.checkpoint import RelationalCheckpointSaver
from harness_service.queue import RelationalTaskQueue
from harness_service.worker import AdapterCatalog, Worker


class GraphContracts:
    def setUp(self):
        # Reuse only fixture methods, not the Structured Agent tests.
        self.fixture.setUp(self)
        self.policy=RunPolicy(route="graph-test",adapter="deep-agents-relational")
        self.profile=replace(self.profile,policy=self.policy)
        self.queue=RelationalTaskQueue(self.plane,[self.profile])

    def catalog(self,*messages):
        c=AdapterCatalog()
        c.register(self.policy.route,self.policy.adapter,
                   lambda runtime,policy,tid:RelationalDeepHarnessAgent(runtime,model(*messages),policy))
        return c

    @staticmethod
    def tool_call():
        return AIMessage(content="",tool_calls=[{"name":"support_counts","args":{"arguments":{}},
                                                "id":"graph-call","type":"tool_call"}])

    def test_recover_durable_interrupt_and_resume_on_different_worker(self):
        tid=self.task()["id"]
        first=self.queue.claim(self.tokens["worker"])
        old=self.queue.session(self.tokens["worker"],first)
        agent=self.catalog(self.tool_call()).build(old,first.policy,tid)
        # Simulate crash after durable graph interrupt but before task settlement.
        agent._check_engine(tid,"created")
        agent._claim(tid,"created")
        task=old.get_task(tid)
        with agent._checkpoint() as saver:
            graph=agent._graph(task,saver)
            graph.invoke(agent._initial(task),agent._config(tid))
            saved=saver.get_tuple(agent._config(tid))
            self.assertIsNotNone(saved.parent_config)
            self.assertGreater(len(list(saver.list(agent._config(tid)))),1)
        self.expire(tid)
        q=self.reopened()
        self.assertTrue(Worker(q,self.tokens["worker"],self.catalog()).run_once())
        self.assertEqual(q.get(self.tokens["requester"],tid)["queue"],"parked")
        pending=q.pending(self.tokens["reviewer"],tid)
        self.assertEqual(pending["call_id"],"graph-call")
        for action in (lambda:saver.get_tuple(saved.config),
                       lambda:saver.put(saved.config,saved.checkpoint,saved.metadata,{}),
                       lambda:saver.put_writes(saved.config,[("test","stale")],"node")):
            with self.assertRaises(PermissionError):
                action()
        q.review(self.tokens["reviewer"],tid,pending["call_id"],pending["binding"],True)
        self.assertTrue(Worker(self.reopened(),self.tokens["worker"],
                              self.catalog(AIMessage(content="Complete"))).run_once())
        done=q.get(self.tokens["requester"],tid)
        self.assertEqual((done["queue"],done["calls_used"],done["answer"]),("done",1,"Complete"))
        self.assertEqual(q.result(self.tokens["requester"],tid,"graph-call")["total"],1)
        self.assertEqual(q.execution(self.tokens["requester"],tid)["usage"]["model_calls"],2)

    def test_real_process_loss_after_durable_graph_interrupt(self):
        tid=self.task()["id"]
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            token=root/"worker.token"
            token.write_text(self.tokens["worker"])
            token.chmod(0o600)
            ready=root/"ready"
            script="""
import sys,time
from pathlib import Path
from harness_core import ControlPlane,PluginRegistry,PostgresBackend
from harness_core.adapters.deep_agents import RelationalDeepHarnessAgent
from harness_plugins.support import support_plugin
from harness_service.queue import RelationalTaskQueue
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
class Model(GenericFakeChatModel):
    def bind_tools(self,tools,**kwargs): return self
r=PluginRegistry();r.register(support_plugin())
if sys.argv[3]=='sqlite':
    plane=ControlPlane(r,sys.argv[4])
else:
    plane=ControlPlane(r,backend=PostgresBackend(Path(sys.argv[4]).read_text(),schema=sys.argv[5],pool_size=2))
q=RelationalTaskQueue(plane,[])
token=Path(sys.argv[1]).read_text()
c=q.claim(token)
runtime=q.session(token,c)
agent=RelationalDeepHarnessAgent(runtime,Model(messages=iter([AIMessage(content='',tool_calls=[
    {'name':'support_counts','args':{'arguments':{}},'id':'process-call','type':'tool_call'}])])),c.policy)
agent.start(c.task_id)
Path(sys.argv[2]).write_text('ready')
while True: time.sleep(1)
"""
            process=subprocess.Popen([sys.executable,"-c",script,str(token),str(ready),*self.child_flags(root)],
                                     stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            try:
                deadline=time.monotonic()+15
                while not ready.exists():
                    if process.poll() is not None or time.monotonic()>deadline:
                        self.fail("graph subprocess failed to persist interrupt")
                    time.sleep(.05)
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)
        # Expire deterministically after process loss; real expiry itself is
        # already exercised in the shared lease suite.
        self.expire(tid)
        q=self.reopened()
        self.assertTrue(Worker(q,self.tokens["worker"],self.catalog()).run_once())
        p=q.pending(self.tokens["reviewer"],tid)
        self.assertEqual(p["call_id"],"process-call")
        q.review(self.tokens["reviewer"],tid,p["call_id"],p["binding"],True)
        Worker(self.reopened(),self.tokens["worker"],self.catalog(AIMessage(content="Recovered"))).run_once()
        self.assertEqual(q.get(self.tokens["requester"],tid)["answer"],"Recovered")
        self.assertEqual(q.execution(self.tokens["requester"],tid)["usage"]["model_calls"],2)

    def test_storage_failure_leaves_running_graph_for_fenced_recovery(self):
        from unittest.mock import patch
        from harness_core.storage import StorageUnavailable
        tid=self.task()["id"]
        with patch.object(RelationalCheckpointSaver,"get_tuple",side_effect=StorageUnavailable("unknown")):
            with self.assertRaises(StorageUnavailable):
                Worker(self.queue,self.tokens["worker"],self.catalog()).run_once()
        view=self.queue.get(self.tokens["requester"],tid)
        self.assertEqual((view["queue"],view["status"]),("claimed","running"))
        self.expire(tid)
        Worker(self.reopened(),self.tokens["worker"],self.catalog(self.tool_call())).run_once()
        self.assertEqual(self.queue.get(self.tokens["requester"],tid)["queue"],"parked")

    def test_checkpoint_quota_rollback_and_revocation(self):
        from unittest.mock import patch
        tid=self.task()["id"]
        claim=self.queue.claim(self.tokens["worker"])
        runtime=self.queue.session(self.tokens["worker"],claim)
        runtime.claim(tid,"created",execution_policy=self.policy)
        saver=RelationalCheckpointSaver(runtime)
        config={"configurable":{"thread_id":tid}}
        with patch("harness_core.adapters.checkpoint.MAX_TASK_STORAGE",1):
            with self.assertRaisesRegex(ValueError,"quota"):
                saver.put(config,{"id":"test","channel_values":{}},{},{})
        self.assertIsNone(saver.get_tuple(config))
        self.plane.revoke_principal("alpha","reviewer")
        with self.assertRaises(PermissionError):
            saver.get_tuple(config)

    def test_scope_and_rejection(self):
        tid=self.task()["id"]
        other=self.task("other")["id"]
        claim=self.queue.claim(self.tokens["worker"])
        runtime=self.queue.session(self.tokens["worker"],claim)
        saver=RelationalCheckpointSaver(runtime)
        with self.assertRaises(PermissionError):
            saver.get_tuple({"configurable":{"thread_id":other}})
        with self.assertRaises(ValueError):
            RelationalCheckpointSaver(self.plane.session(self.tokens["worker"]))
        agent=self.catalog(self.tool_call()).build(runtime,claim.policy,tid)
        agent.start(tid)
        req=agent.pending(tid)
        self.queue.settle(self.tokens["worker"],claim,pending=req)
        p=self.queue.pending(self.tokens["reviewer"],tid)
        self.queue.review(self.tokens["reviewer"],tid,p["call_id"],p["binding"],False)
        Worker(self.reopened(),self.tokens["worker"],
               self.catalog(AIMessage(content="Declined"))).run_once()
        done=self.queue.get(self.tokens["requester"],tid)
        self.assertEqual((done["queue"],done["calls_used"]),("done",0))

    def test_relational_profile_requires_lease(self):
        with self.assertRaises(ValueError):
            replace(self.profile,lease=None)

    def test_consumed_interrupt_is_blocked_not_replayed(self):
        tid=self.task()["id"]
        Worker(self.queue,self.tokens["worker"],self.catalog(self.tool_call())).run_once()
        p=self.queue.pending(self.tokens["reviewer"],tid)
        self.queue.review(self.tokens["reviewer"],tid,p["call_id"],p["binding"],True)
        claim=self.queue.claim(self.tokens["worker"])
        req,approved=self.queue.reviewed(self.tokens["worker"],claim)
        runtime=self.queue.session(self.tokens["worker"],claim)
        runtime.claim(tid,"waiting_approval",execution_policy=self.policy)
        runtime.confirm_decision(req,approve=approved)
        runtime.execute(tid,req.call_id,req.tool,req.arguments)
        # Crash before the native interrupt records the tool result.
        self.expire(tid)
        Worker(self.reopened(),self.tokens["worker"],self.catalog()).run_once()
        view=self.queue.get(self.tokens["requester"],tid)
        self.assertEqual((view["queue"],view["status"],view["calls_used"]),("blocked","failed",1))
        self.assertEqual(self.queue.execution(self.tokens["requester"],tid)["usage"]["model_calls"],1)


class SQLiteGraphTest(GraphContracts,unittest.TestCase):
    fixture=SQLiteLeaseTest
    child_flags=SQLiteLeaseTest.child_flags
    open_plane=SQLiteLeaseTest.open_plane
    task=SQLiteLeaseTest.task
    expire=SQLiteLeaseTest.expire
    reopened=SQLiteLeaseTest.reopened


@unittest.skipUnless(os.environ.get("HARNESS_TEST_POSTGRES_DSN"),"requires PostgreSQL DSN")
class PostgresGraphTest(GraphContracts,unittest.TestCase):
    fixture=PostgresLeaseTest
    child_flags=PostgresLeaseTest.child_flags
    open_plane=PostgresLeaseTest.open_plane
    task=PostgresLeaseTest.task
    expire=PostgresLeaseTest.expire
    reopened=PostgresLeaseTest.reopened

# Avoid unittest collecting imported fixture test classes a second time.
del SQLiteLeaseTest, PostgresLeaseTest
