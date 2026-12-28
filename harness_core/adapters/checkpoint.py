"""Synchronous LangGraph saver with task-scoped, transactionally fenced I/O.

Only the trusted relational adapter may use this; no public checkpoint API.
"""
import base64
import json

from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple, WRITES_IDX_MAP, writes_sort_key
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from harness_core.checkpoints import RELATIONAL_GRAPH_ADAPTER
from harness_core.control import ManagedRuntime
from harness_core.execution import ExecutionLedger

MAX_VALUE = 2 * 1024 * 1024
MAX_TASK_STORAGE = 32 * 1024 * 1024
MAX_ROWS = 4096


def _string(value, maximum, *, empty=False):
    if not isinstance(value,str) or (not value and not empty) or len(value)>maximum or not value.isascii() or "\x00" in value:
        raise ValueError("invalid checkpoint identifier")
    return value


class RelationalCheckpointSaver(BaseCheckpointSaver):
    def __init__(self, runtime):
        if not isinstance(runtime,ManagedRuntime) or runtime._fence is None:
            raise ValueError("fenced worker runtime required")
        super().__init__(serde=JsonPlusSerializer(pickle_fallback=False,allowed_msgpack_modules=None))
        self.runtime=runtime
        self.task_id=runtime._fence.task_id

    def _key(self,config):
        c=config["configurable"]
        if c["thread_id"]!=self.task_id:
            raise PermissionError("checkpoint thread unavailable")
        ns=_string(c.get("checkpoint_ns",""),2048,empty=True)
        cid=c.get("checkpoint_id")
        return ns,_string(cid,128) if cid is not None else None

    def _config(self,ns,cid):
        return {"configurable":{"thread_id":self.task_id,"checkpoint_ns":ns,"checkpoint_id":cid}}

    def _op(self,name,fn,*,write=False):
        def op(db,p,task,a):
            self.runtime._plane._participants(db,a,task)
            policy=json.loads(ExecutionLedger._row(db,task.id)["policy"])
            if policy["adapter"]!=RELATIONAL_GRAPH_ADAPTER:
                raise PermissionError("checkpoint adapter not authorized")
            if task.status not in ({"running"} if write else {"running","waiting_approval","failed"}):
                raise PermissionError("checkpoint task state unavailable")
            result=fn(db)
            if write:
                # Include indexed identifiers/metadata in the logical quota.
                size=rows=0
                for table,expression in (
                    ("graph_checkpoints","length(namespace)+length(checkpoint_id)+length(coalesce(parent_id,''))+length(kind)+length(payload)+length(metadata)"),
                    ("graph_writes","length(namespace)+length(checkpoint_id)+length(node_id)+length(task_path)+length(channel)+length(kind)+length(payload)")):
                    stats=db.execute(f"SELECT count(*) AS n,coalesce(sum({expression}),0) AS size FROM {table} WHERE task_id=?",
                                     (self.task_id,)).fetchone()
                    size+=stats["size"]
                    rows+=stats["n"]
                if size>MAX_TASK_STORAGE or rows>MAX_ROWS:
                    raise ValueError("checkpoint storage quota exceeded")
            return result
        return self.runtime._task_op(name,self.task_id,"worker",op)

    def _pack(self,value):
        kind,payload=self.serde.dumps_typed(value)
        if kind not in {"msgpack","json","bytes","bytearray","null"} or len(payload)>MAX_VALUE:
            raise ValueError("checkpoint value unsupported or too large")
        return kind,base64.b64encode(payload).decode("ascii")

    def _unpack(self,kind,payload):
        if kind not in {"msgpack","json","bytes","bytearray","null"}:
            raise ValueError("unsupported checkpoint type")
        raw=base64.b64decode(payload,validate=True)
        if len(raw)>MAX_VALUE:
            raise ValueError("checkpoint value too large")
        return self.serde.loads_typed((kind,raw))

    def _tuple(self,db,row):
        ns,cid=row["namespace"],row["checkpoint_id"]
        pending=db.execute("""SELECT * FROM graph_writes WHERE task_id=? AND namespace=? AND checkpoint_id=?
                              """,(self.task_id,ns,cid)).fetchall()
        pending=sorted(pending,key=lambda w:writes_sort_key(w["task_path"],w["node_id"],w["idx"]))
        return CheckpointTuple(self._config(ns,cid),self._unpack(row["kind"],row["payload"]),
                               json.loads(row["metadata"]),
                               self._config(ns,row["parent_id"]) if row["parent_id"] else None,
                               [(w["node_id"],w["channel"],self._unpack(w["kind"],w["payload"])) for w in pending])

    def get_tuple(self,config):
        ns,cid=self._key(config)
        def op(db):
            sql="SELECT * FROM graph_checkpoints WHERE task_id=? AND namespace=?"
            args=(self.task_id,ns)
            if cid is not None:
                sql+=" AND checkpoint_id=?"
                args+=(cid,)
            row=db.execute(sql+" ORDER BY checkpoint_id DESC LIMIT 1",args).fetchone()
            return self._tuple(db,row) if row else None
        return self._op("checkpoint_read",op)

    def list(self,config,*,filter=None,before=None,limit=None):
        ns,cid=self._key(config) if config is not None else (None,None)
        if limit is not None and (type(limit) is not int or not 0<=limit<=MAX_ROWS):
            raise ValueError("invalid checkpoint list limit")
        before_id=self._key(before)[1] if before is not None else None
        def op(db):
            sql="SELECT * FROM graph_checkpoints WHERE task_id=?"
            args=(self.task_id,)
            for condition,value in (("namespace=?",ns),("checkpoint_id=?",cid),("checkpoint_id<?",before_id)):
                if value is not None:
                    sql+=" AND "+condition
                    args+=(value,)
            result=[]
            for row in db.execute(sql+" ORDER BY checkpoint_id DESC",args):
                if limit is not None and len(result)>=limit:
                    break
                meta=json.loads(row["metadata"])
                if filter and any(k not in meta or meta[k]!=v for k,v in filter.items()):
                    continue
                result.append(self._tuple(db,row))
            return result
        yield from self._op("checkpoint_list",op)

    def put(self,config,checkpoint,metadata,new_versions):
        ns,parent=self._key(config)
        cid=_string(checkpoint["id"],128)
        kind,payload=self._pack(checkpoint)
        # Store graph-emitted metadata only, not arbitrary configurable
        # values (which may contain Host secrets).
        meta=json.dumps(metadata,ensure_ascii=True,allow_nan=False,separators=(",",":"))
        if len(meta)>MAX_VALUE:
            raise ValueError("checkpoint metadata too large")
        def op(db):
            db.execute("""INSERT INTO graph_checkpoints VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(task_id,namespace,checkpoint_id) DO UPDATE SET
                parent_id=excluded.parent_id,kind=excluded.kind,payload=excluded.payload,metadata=excluded.metadata""",
                       (self.task_id,ns,cid,parent,kind,payload,meta))
        self._op("checkpoint_write",op,write=True)
        return self._config(ns,cid)

    def put_writes(self,config,writes,task_id,task_path=""):
        ns,cid=self._key(config)
        _string(cid,128)
        _string(task_id,128)
        _string(task_path,2048,empty=True)
        if len(writes)>MAX_ROWS:
            raise ValueError("too many checkpoint writes")
        special=all(channel in WRITES_IDX_MAP for channel,_ in writes)
        def op(db):
            size=0
            for idx,(channel,value) in enumerate(writes):
                _string(channel,2048)
                kind,payload=self._pack(value)
                size+=len(payload)
                if size>MAX_TASK_STORAGE:
                    raise ValueError("checkpoint batch quota exceeded")
                sql="""INSERT INTO graph_writes VALUES(?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(task_id,namespace,checkpoint_id,node_id,idx) """
                sql+=("DO UPDATE SET task_path=excluded.task_path,channel=excluded.channel,kind=excluded.kind,payload=excluded.payload"
                      if special else "DO NOTHING")
                db.execute(sql,(self.task_id,ns,cid,task_id,task_path,WRITES_IDX_MAP.get(channel,idx),channel,kind,payload))
        self._op("checkpoint_pending_write",op,write=True)
