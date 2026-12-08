-- Fork-only: dashboard chat turns that are still running, so `octop run` can continue the
-- ones a restart cut off. Not a numbered migration: run_migrations() applies this file
-- idempotently on every start through _ensure_web_turn_markers_schema(), see migrate.py.
-- One row per thread (turns on a thread run one at a time); a finished turn deletes its row.
CREATE TABLE IF NOT EXISTS web_turn_markers (
 thread_id TEXT PRIMARY KEY,
 turn_id TEXT NOT NULL,
 agent_id TEXT NOT NULL,
 user_id INTEGER NOT NULL,
 -- The `octop run` process that ran the turn; a new process only looks at other boots.
 boot_id TEXT NOT NULL,
 started_at INTEGER NOT NULL,
 -- Refreshed about once a minute while the turn runs: when the process was last seen alive.
 seen_at INTEGER NOT NULL,
 -- 1 when the turn was itself an automatic resume; such a turn is not resumed again.
 auto_resumed INTEGER NOT NULL DEFAULT 0,
 -- The turn's inbound metadata (MCP servers, skills, model, ...) without attachments.
 metadata TEXT NOT NULL DEFAULT '{}'
);
