"""SDK-independent durable graph checkpoint schema."""
RELATIONAL_GRAPH_ADAPTER = "deep-agents-relational"


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS graph_checkpoints(
        task_id TEXT NOT NULL REFERENCES control_assignments(task_id),
        namespace TEXT NOT NULL, checkpoint_id TEXT NOT NULL, parent_id TEXT,
        kind TEXT NOT NULL, payload TEXT NOT NULL, metadata TEXT NOT NULL,
        PRIMARY KEY(task_id,namespace,checkpoint_id))""")
    # Pending writes may precede their checkpoint; scope to the task instead.
    db.execute("""CREATE TABLE IF NOT EXISTS graph_writes(
        task_id TEXT NOT NULL REFERENCES control_assignments(task_id),
        namespace TEXT NOT NULL, checkpoint_id TEXT NOT NULL, node_id TEXT NOT NULL,
        task_path TEXT NOT NULL, idx INTEGER NOT NULL, channel TEXT NOT NULL,
        kind TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(task_id,namespace,checkpoint_id,node_id,idx))""")
