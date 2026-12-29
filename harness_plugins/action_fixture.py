"""Offline action adapter examples. Only a disposable local effect ledger.

The external fixture database is deliberately separate from Harness storage:
the two commits cannot be atomic. Never point this adapter at business data.
"""
import os
from pathlib import Path
import sqlite3

from harness_core.actions import ActionSpec
from harness_core.contracts import Field, encode, fingerprint


class FixtureAdapter:
    def __init__(self,path,kind,*,undo_kind=None,crash=False):
        self.path=path
        self.kind=kind
        self.undo_kind=undo_kind
        self.crash=crash

    def execute(self,key,tenant,arguments,*,parent):
        raw=encode(arguments)
        with sqlite3.connect(self.path,timeout=5) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS effects(
                id TEXT PRIMARY KEY, tenant TEXT NOT NULL, kind TEXT NOT NULL,
                arguments TEXT NOT NULL, parent TEXT UNIQUE)""")
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT tenant,kind,arguments,parent FROM effects WHERE id=?",(key,)).fetchone()
            expected=(tenant,self.kind,raw,parent)
            if row is not None:
                if row!=expected: raise ValueError("fixture idempotency conflict")
            else:
                if self.undo_kind:
                    prior=db.execute("SELECT tenant,kind,arguments,parent FROM effects WHERE id=?",(parent,)).fetchone()
                    if prior!=(tenant,self.undo_kind,raw,None):
                        raise ValueError("fixture compensation target mismatch")
                elif parent is not None:
                    raise ValueError("unexpected fixture parent")
                db.execute("INSERT INTO effects VALUES(?,?,?,?,?)",(key,*expected))
        if self.crash:
            # Explicit disposable test-only failure injection: external commit
            # already completed, no Harness receipt settlement occurs.
            os._exit(73)
        return {"fixture_receipt":key,"kind":self.kind}

    def lookup(self,key,tenant,arguments,*,parent):
        if not self.path.exists(): return None
        with sqlite3.connect(self.path.as_uri()+"?mode=ro",uri=True,timeout=5) as db:
            row=db.execute("SELECT tenant,kind,arguments,parent FROM effects WHERE id=?",(key,)).fetchone()
        if row!=(tenant,self.kind,encode(arguments),parent): return None
        return {"fixture_receipt":key,"kind":self.kind}


def fixture_actions(config):
    if set(config)!={"fixture_db","crash_after_knowledge_commit"} or type(config["crash_after_knowledge_commit"]) is not bool:
        raise ValueError("explicit fixture configuration required")
    path=Path(config["fixture_db"])
    if not path.is_absolute() or path.name!="external-fixture.sqlite":
        raise ValueError("use a disposable absolute fixture path")
    rev="fixture-"+fingerprint(encode(config))[:32]
    ticket=(Field("ticket","string"),)
    document=(Field("document","string"),)
    report=(Field("report_id","string"),)
    return (
        ActionSpec("support","1.0.0","label",ticket,rev,FixtureAdapter(path,"label"),risk="medium"),
        ActionSpec("support","1.0.0","unlabel",ticket,rev,FixtureAdapter(path,"unlabel",undo_kind="label"),compensates="label"),
        ActionSpec("knowledge","1.0.0","archive",document,rev,FixtureAdapter(path,"archive",crash=config["crash_after_knowledge_commit"])),
        ActionSpec("quant","1.0.0","publish_research",report,rev,FixtureAdapter(path,"publish_research"),risk="medium"),
    )
