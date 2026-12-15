"""Common Bots schema; dialect differences are explicit DDL types."""

# 39 fences older workers whose reconciliation deletes every retained VM.
# Sleeping allocation records must never be opened by those workers.
# 40 adds task_files: the Library files a person attached to a message.
# 41 adds bot_time_zone_settings (the person's IANA time zone), tasks.failure (why a turn
# stopped, as a closed kind), bot_create_requests (a retried create returns the owl it already
# made), routine retries (schedule_health), Run now requests and schedule_runs.origin.
# 42 adds bot_about_me (what the person wrote about themselves, shared by all their owls),
# about_me_suggestions (facts owls offered to add to it, and what the person chose),
# setup_proposals (an owl's own setup for the person to apply), bot_plugin_grants (which
# connected apps each owl may use), bot_app_needs (an app a turn needed that was off for the
# owl or not connected), routine_access (what a routine's runs need and what the person
# allowed for it), browser_baselines (an owl's saved browser storage that belongs to no task:
# a person signing in while only viewing its computer, or signing it out of a site) and
# bots.color and bots.background (the look the person picked for an owl's face).
# 43 adds bots.pinned_at and bots.archived_at (when the person pinned an owl to the top of their
# list, and when they archived it: its routines and file events rest until it comes back),
# bots.model (the model an owl thinks with, from those its place offers), owl_moves and
# owl_move_files (an owl arriving from the person's other place, hidden until every part and
# file has arrived and been checked), queued_messages (a message the person sent in chat,
# which they can change or cancel while it waits for its owl) and reply_reactions (the
# person's thumbs up or down on an owl's reply, with an optional note, read back by the
# owl's later turns).
# 44 adds routine_suggestions (a routine an owl offered under its reply for a need the person
# showed repeats, and what the person chose: turned on or Not now, remembered by fingerprint),
# rooms (one conversation the person has with several of their owls; its id is its chat's
# id), room_members (the owls in it, in their order) and room_turns (the person's message each
# owl's turn in a room answers, when one message went to several owls).
# 45 adds playbooks (short procedures an owl writes for itself after a run that worked, one row
# per version; playbooks.py).
# 46 adds bot_action_reviews.effect (what a step waiting for the person would do, as the page's
# structure settled it or the action reviewer named it; NULL when nothing named one).
# 47 adds check_backs (an owl coming back to its chat later by itself: check_backs.py).
# 48 adds tasks.restarts (how many times a turn a restart cut off was started again: at most once,
# and only when nothing it did reached outside the owl's own records; Store.recover).
# 49 adds queued_messages.steer_target and steer_state: a waiting message the person sent now to
# the turn that is running (steering.py), and whether that turn read it or it waits its turn.
# 50 adds memory_capture_state (where an owl's after-chat memory read got to, when its next read
# is due, and its last memory tidy-up: memory_capture.py).
# 51 adds schedules.model (the model a routine's runs think with, from those the owl's place
# offers; NULL: the owl's own).
# Two lines used 52: the release added bots.reasoning_effort; the Owl candidate added
# coordinator selection, durable assignments and task conversation visibility.
# 53 binds assignment routines to their original, explicitly approved assignments.
# 54 records the built-in assistant and the manual coordinator to restore when it loses
# authority.
# 55 publishes approved Assistant handoffs in the recipient's conversation.
# 56 records the immutable Library revisions proposed, delivered, checked and returned on a handoff.
# 57 stores the versioned, user-saved JSON state of each interactive HTML Library series.
# 58 adds Owl conversations, room files, connected events and shareable results.
# 59 records withdrawn results without deleting their Library revisions.
# 60 unifies the two lines. Setup installs missing tables and columns on either shape
# before allowing workers to open the database at the combined version.
# 61 remembers the browser language selected in each owner's desktop app.
# 71 records confirmed legacy Owl Full access separately from the two-mode settings.
# 72 records tapbacks by message, actor and emoji.
# 73 binds independent worker briefs to their originating foreground task.
SCHEMA_VERSION = 73

# The queued_messages columns schema 49 adds, for a database made before it, and the index that
# finds the messages a running turn has still to read (steering.py).
STEER_COLUMNS = (
    ("steer_target", "TEXT"),
    ("steer_state", "TEXT CHECK(steer_state IN ('pending','applied','queued'))"),
)
STEER_INDEX = (
    "CREATE INDEX IF NOT EXISTS queued_messages_steers ON queued_messages(steer_target) "
    "WHERE steer_state='pending'"
)


def schema(*, postgres=False):
    return _DDL.format(
        sequence="BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"
        if postgres
        else "INTEGER PRIMARY KEY AUTOINCREMENT",
        real="DOUBLE PRECISION" if postgres else "REAL",
        blob="BYTEA" if postgres else "BLOB",
        rowid="rowid BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE," if postgres else "",
    )


_DDL = """
                CREATE TABLE IF NOT EXISTS cloud_accounts (
                    owner TEXT PRIMARY KEY, credential TEXT NOT NULL,
                    updated_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS owl_publication_owners (
                    owner TEXT PRIMARY KEY, revocation_epoch INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS owl_publications (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, source TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('conversation','dashboard')),
                    title TEXT NOT NULL, content TEXT NOT NULL,
                    version INTEGER NOT NULL, updated_at {real} NOT NULL,
                    UNIQUE(owner,kind,source)
                );
                CREATE TABLE IF NOT EXISTS owl_publication_readers (
                    publication TEXT NOT NULL REFERENCES owl_publications(id) ON DELETE CASCADE,
                    account TEXT NOT NULL, address TEXT NOT NULL, PRIMARY KEY(publication,account)
                );
                CREATE INDEX IF NOT EXISTS owl_publication_inbox ON owl_publication_readers(account);
                CREATE TABLE IF NOT EXISTS host_maintenance (
                    id INTEGER PRIMARY KEY CHECK(id=1), token TEXT NOT NULL,
                    expires_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bots (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL,
                    purpose TEXT NOT NULL, instructions TEXT NOT NULL,
                    memory_enabled INTEGER NOT NULL, files_enabled INTEGER NOT NULL,
                    created_at {real} NOT NULL, updated_at {real} NOT NULL
                );
                CREATE INDEX IF NOT EXISTS bots_owner ON bots(owner);
                -- A move claim (move_claims.py): the owl is held in place while the desktop app
                -- moves it to New Owls, and stays archived for good once moved_at is set. It needs
                -- no schema version: workers that predate it never claim an owl.
                CREATE TABLE IF NOT EXISTS owl_move_claims (
                    bot_id TEXT PRIMARY KEY, owner TEXT NOT NULL, claim TEXT NOT NULL,
                    claimed_at {real} NOT NULL,
                    was_archived INTEGER NOT NULL CHECK(was_archived IN (0,1)),
                    moved_at {real}
                );
                CREATE INDEX IF NOT EXISTS owl_move_claims_owner ON owl_move_claims(owner);
                CREATE TABLE IF NOT EXISTS bot_create_requests (
                    owner TEXT NOT NULL, request_id TEXT NOT NULL,
                    bot_id TEXT NOT NULL REFERENCES bots(id), setup_hash TEXT NOT NULL,
                    created_at {real} NOT NULL, PRIMARY KEY(owner, request_id)
                );
                CREATE TABLE IF NOT EXISTS bot_reply_review_settings (
                    owner TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
                );
                -- The person's IANA time zone, sent by their app. No row: not known yet (UTC).
                CREATE TABLE IF NOT EXISTS bot_time_zone_settings (
                    owner TEXT PRIMARY KEY, time_zone TEXT NOT NULL,
                    updated_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_browser_language (
                    owner TEXT PRIMARY KEY, language TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_review_settings (
                    bot_id TEXT PRIMARY KEY REFERENCES bots(id), mode TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS owl_full_access (
                    bot_id TEXT PRIMARY KEY REFERENCES bots(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS bot_action_rules (
                    id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                    effect TEXT NOT NULL CHECK(effect IN ('allow','ask')),
                    description TEXT NOT NULL, action TEXT,
                    source_review_id TEXT UNIQUE, revision INTEGER NOT NULL,
                    deleted INTEGER NOT NULL DEFAULT 0,
                    created_at {real} NOT NULL, updated_at {real} NOT NULL
                );
                CREATE INDEX IF NOT EXISTS bot_action_rules_bot ON bot_action_rules(bot_id,deleted);
                CREATE TABLE IF NOT EXISTS chats (
                    id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                    title TEXT NOT NULL, created_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS owl_chat_threads (
                    chat_id TEXT PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE,
                    bot_id TEXT NOT NULL REFERENCES bots(id), request_id TEXT NOT NULL,
                    UNIQUE(bot_id,request_id)
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id),
                    bot_id TEXT NOT NULL REFERENCES bots(id), owner TEXT NOT NULL,
                    request_id TEXT NOT NULL, message TEXT NOT NULL, status TEXT NOT NULL,
                    config TEXT NOT NULL, created_at {real} NOT NULL, updated_at {real} NOT NULL,
                    error TEXT, calls INTEGER NOT NULL DEFAULT 0, output TEXT NOT NULL DEFAULT '',
                    conversation_visible INTEGER NOT NULL DEFAULT 1 CHECK(conversation_visible IN (0,1)),
                    UNIQUE(owner, request_id)
                );
                CREATE TABLE IF NOT EXISTS owl_coordinators (
                    owner TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id)
                );
                CREATE TABLE IF NOT EXISTS owl_assistants (
                    owner TEXT PRIMARY KEY,
                    bot_id TEXT NOT NULL UNIQUE REFERENCES bots(id),
                    previous_coordinator_id TEXT REFERENCES bots(id)
                );
                CREATE TABLE IF NOT EXISTS owl_assignments (
                    id TEXT PRIMARY KEY,
                    source_task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
                    recipient_bot_id TEXT NOT NULL REFERENCES bots(id),
                    recipient_name TEXT NOT NULL,
                    brief TEXT NOT NULL,
                    expected_result TEXT NOT NULL,
                    work_scope TEXT NOT NULL DEFAULT 'text',
                    decision TEXT NOT NULL CHECK(decision IN ('proposed','declined','cancelled','approved')),
                    child_task_id TEXT UNIQUE REFERENCES tasks(id),
                    verification TEXT,
                    created_at {real} NOT NULL
                );
                CREATE INDEX IF NOT EXISTS owl_assignments_recipient
                    ON owl_assignments(recipient_bot_id);
                CREATE TABLE IF NOT EXISTS owl_assignment_files (
                    assignment_id TEXT PRIMARY KEY REFERENCES owl_assignments(id) ON DELETE CASCADE,
                    proposed TEXT NOT NULL DEFAULT '[]', inputs TEXT NOT NULL DEFAULT '[]',
                    checkpoint_ids TEXT, repair TEXT, recipient_artifact_id TEXT, outputs TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE IF NOT EXISTS bot_local_devices (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL,
                    platform TEXT NOT NULL, session_id TEXT NOT NULL,
                    connected INTEGER NOT NULL, seen {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_local_requests (
                    id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                    task_id TEXT NOT NULL REFERENCES tasks(id), device_id TEXT NOT NULL REFERENCES bot_local_devices(id),
                    kind TEXT NOT NULL, arguments TEXT NOT NULL, generation TEXT NOT NULL,
                    status TEXT NOT NULL, session_id TEXT, result TEXT, created_at {real} NOT NULL
                );
                CREATE INDEX IF NOT EXISTS bot_local_requests_device ON bot_local_requests(device_id,status);
                CREATE TABLE IF NOT EXISTS bot_local_device_grants (
                    token_hash TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES bot_local_devices(id),
                    owner TEXT NOT NULL, revoked INTEGER NOT NULL, created_at {real} NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS bot_local_active_grant
                    ON bot_local_device_grants(device_id) WHERE revoked=0;
                CREATE TABLE IF NOT EXISTS bot_local_admissions (
                    request_id TEXT PRIMARY KEY REFERENCES bot_local_requests(id),
                    token_hash TEXT NOT NULL REFERENCES bot_local_device_grants(token_hash)
                );
                CREATE TABLE IF NOT EXISTS bot_computer_control (
                    bot_id TEXT PRIMARY KEY REFERENCES bots(id),
                    task_id TEXT REFERENCES tasks(id), session_id TEXT NOT NULL,
                    state TEXT NOT NULL, updated_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_action_reviews (
                    id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                    task_id TEXT NOT NULL REFERENCES tasks(id), action TEXT NOT NULL,
                    generation TEXT NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL,
                    created_at {real} NOT NULL, decided_at {real}, reason TEXT NOT NULL DEFAULT '',
                    effect TEXT
                );
                CREATE INDEX IF NOT EXISTS bot_action_reviews_task ON bot_action_reviews(task_id,status);
                CREATE INDEX IF NOT EXISTS tasks_queue ON tasks(status, created_at);
                DROP INDEX IF EXISTS one_active_task_per_chat;
                CREATE UNIQUE INDEX IF NOT EXISTS one_foreground_task_per_chat
                    ON tasks(chat_id) WHERE status IN ('running','cancelling');
                CREATE TABLE IF NOT EXISTS messages ({rowid}
                    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL REFERENCES chats(id),
                    task_id TEXT NOT NULL REFERENCES tasks(id), role TEXT NOT NULL,
                    content TEXT NOT NULL, created_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    seq {sequence}, task_id TEXT NOT NULL REFERENCES tasks(id),
                    kind TEXT NOT NULL, data TEXT NOT NULL, created_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                    title TEXT NOT NULL, content TEXT NOT NULL, status TEXT NOT NULL,
                    source_task_id TEXT REFERENCES tasks(id), created_at {real} NOT NULL,
                    updated_at {real} NOT NULL
                );
                CREATE INDEX IF NOT EXISTS memories_bot ON memories(bot_id);
                CREATE TABLE IF NOT EXISTS memory_applicability (
                    memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
                    source_hash TEXT NOT NULL, scope TEXT NOT NULL CHECK(scope IN ('general','contextual'))
                );
                CREATE TABLE IF NOT EXISTS files (
                    id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                    name TEXT NOT NULL, content TEXT NOT NULL, source_task_id TEXT REFERENCES tasks(id),
                    created_at {real} NOT NULL, updated_at {real} NOT NULL,
                    series_id TEXT NOT NULL, revision INTEGER NOT NULL, UNIQUE(bot_id,name,revision)
                );
                CREATE TABLE IF NOT EXISTS file_payloads ({rowid}
                    file_id TEXT PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                    data {blob} NOT NULL, media_type TEXT NOT NULL, sha256 TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS interactive_result_states (
                    series_id TEXT PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                    version BIGINT NOT NULL CHECK(version > 0), data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS owl_query_files (
                    file_id TEXT PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                    sources TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS owl_withdrawn_results (
                    file_id TEXT PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS files_bot_recent ON files(bot_id,created_at DESC,id DESC);
                CREATE INDEX IF NOT EXISTS files_task_recent ON files(bot_id,source_task_id,created_at DESC,id DESC);
                CREATE TABLE IF NOT EXISTS file_uploads ({rowid}
                    id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                    name TEXT NOT NULL, size INTEGER NOT NULL, received INTEGER NOT NULL,
                    status TEXT NOT NULL, expires {real} NOT NULL, request_id TEXT NOT NULL,
                    file_id TEXT, data {blob}, previous_file_id TEXT, UNIQUE(bot_id, request_id)
                );
                CREATE TABLE IF NOT EXISTS clarifications (
                    id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                    source_task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id), question TEXT NOT NULL,
                    options TEXT NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL,
                    answer TEXT, answer_task_id TEXT REFERENCES tasks(id),
                    delivered_to_source INTEGER NOT NULL, created_at {real} NOT NULL, updated_at {real} NOT NULL
                );
                CREATE INDEX IF NOT EXISTS clarifications_bot ON clarifications(bot_id,status);
                CREATE TABLE IF NOT EXISTS browser_task_drafts (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
                    content TEXT NOT NULL, captured_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS provider_calls (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
                    model TEXT NOT NULL, status TEXT NOT NULL, usage TEXT,
                    created_at {real} NOT NULL, updated_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS working_notes (
                    id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                    title TEXT NOT NULL, content TEXT NOT NULL, revision INTEGER NOT NULL,
                    source_task_id TEXT REFERENCES tasks(id), created_at {real} NOT NULL,
                    updated_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS memory_replacements (
                    proposal_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
                    target_id TEXT NOT NULL, expected_updated_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS memory_changes (
                    seq {sequence}, bot_id TEXT NOT NULL REFERENCES bots(id),
                    memory_id TEXT NOT NULL, action TEXT NOT NULL,
                    previous_status TEXT, status TEXT NOT NULL,
                    source_task_id TEXT, related_memory_id TEXT, created_at {real} NOT NULL
                );
                CREATE INDEX IF NOT EXISTS memory_changes_bot ON memory_changes(bot_id,seq);
                CREATE TABLE IF NOT EXISTS note_revisions (
                    note_id TEXT NOT NULL REFERENCES working_notes(id), revision INTEGER NOT NULL,
                    title TEXT NOT NULL, content TEXT NOT NULL,
                    source_task_id TEXT REFERENCES tasks(id), created_at {real} NOT NULL,
                    PRIMARY KEY(note_id,revision)
                );
                CREATE TABLE IF NOT EXISTS note_consolidations (
                    seq {sequence}, source_note_id TEXT NOT NULL REFERENCES working_notes(id),
                    source_revision INTEGER NOT NULL,
                    target_note_id TEXT NOT NULL REFERENCES working_notes(id),
                    target_revision INTEGER NOT NULL,
                    reason TEXT NOT NULL, source_task_id TEXT REFERENCES tasks(id),
                    created_at {real} NOT NULL, restored_at {real}
                );
                CREATE UNIQUE INDEX IF NOT EXISTS note_archive_active
                    ON note_consolidations(source_note_id) WHERE restored_at IS NULL;
                CREATE INDEX IF NOT EXISTS note_consolidation_target
                    ON note_consolidations(target_note_id);
                CREATE INDEX IF NOT EXISTS notes_bot ON working_notes(bot_id);
                CREATE INDEX IF NOT EXISTS chats_bot ON chats(bot_id);
                CREATE INDEX IF NOT EXISTS messages_chat ON messages(chat_id);
                CREATE INDEX IF NOT EXISTS messages_task_source ON messages(task_id,role,created_at,id);
                CREATE INDEX IF NOT EXISTS messages_chat_reply ON messages(chat_id,role,created_at,id);
                CREATE TABLE IF NOT EXISTS schedules (
                    id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                    name TEXT NOT NULL, prompt TEXT NOT NULL, timing TEXT NOT NULL,
                    state TEXT NOT NULL, revision INTEGER NOT NULL, next_run_at {real},
                    pause_reason TEXT, source_task_id TEXT REFERENCES tasks(id),
                    created_at {real} NOT NULL, updated_at {real} NOT NULL, model TEXT
                );
                CREATE TABLE IF NOT EXISTS schedule_requests (
                    bot_id TEXT NOT NULL REFERENCES bots(id), request_id TEXT NOT NULL,
                    schedule_id TEXT NOT NULL REFERENCES schedules(id), payload TEXT NOT NULL,
                    PRIMARY KEY(bot_id, request_id)
                );
                CREATE INDEX IF NOT EXISTS schedules_due ON schedules(state,next_run_at);
                CREATE TABLE IF NOT EXISTS owl_assignment_routines (
                    schedule_id TEXT PRIMARY KEY REFERENCES schedules(id) ON DELETE CASCADE,
                    assignment_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS schedule_runs (
                    id {sequence},
                    schedule_id TEXT NOT NULL REFERENCES schedules(id),
                    schedule_revision INTEGER NOT NULL, scheduled_for {real} NOT NULL,
                    task_id TEXT REFERENCES tasks(id), status TEXT NOT NULL,
                    reason TEXT, config TEXT NOT NULL, created_at {real} NOT NULL,
                    UNIQUE(schedule_id,scheduled_for)
                );
                CREATE INDEX IF NOT EXISTS schedule_runs_task ON schedule_runs(task_id);
                CREATE TABLE IF NOT EXISTS chat_read_cursors (
                    chat_id TEXT PRIMARY KEY REFERENCES chats(id), event_seq INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_task ON events(task_id,seq);
                -- An owl's tasks, and each task's last event of a kind, without reading its events.
                CREATE INDEX IF NOT EXISTS tasks_bot ON tasks(bot_id,created_at,id);
                CREATE INDEX IF NOT EXISTS events_task_kind ON events(task_id,kind,seq);
                CREATE TABLE IF NOT EXISTS coding_workspaces (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL,
                    worker_id TEXT NOT NULL, heartbeat {real} NOT NULL,
                    bot_id TEXT UNIQUE REFERENCES bots(id), session_id TEXT
                );
                CREATE TABLE IF NOT EXISTS coding_jobs (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
                    workspace_id TEXT NOT NULL REFERENCES coding_workspaces(id),
                    session_id TEXT NOT NULL, worker_id TEXT,
                    status TEXT NOT NULL, context TEXT NOT NULL, result TEXT,
                    created_at {real} NOT NULL, updated_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS coding_calls (
                    job_id TEXT NOT NULL REFERENCES coding_jobs(id), request_id TEXT NOT NULL,
                    phase TEXT NOT NULL, request_hash TEXT NOT NULL, call_id TEXT NOT NULL UNIQUE REFERENCES provider_calls(id),
                    response TEXT, PRIMARY KEY(job_id,request_id)
                );
                CREATE TABLE IF NOT EXISTS task_waits (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(id), continuation TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS coding_instructions (
                    job_id TEXT NOT NULL REFERENCES coding_jobs(id), revision INTEGER NOT NULL,
                    source_task_id TEXT NOT NULL REFERENCES tasks(id), content TEXT NOT NULL,
                    created_at {real} NOT NULL, PRIMARY KEY(job_id,revision), UNIQUE(job_id,source_task_id)
                );
                CREATE TABLE IF NOT EXISTS action_proposals (
                    id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                    source_task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id), anchor_task_id TEXT REFERENCES tasks(id),
                    question TEXT NOT NULL, instructions TEXT NOT NULL, status TEXT NOT NULL,
                    revision INTEGER NOT NULL, bot_updated_at {real} NOT NULL, visible_after {real} NOT NULL,
                    task_id TEXT REFERENCES tasks(id), created_at {real} NOT NULL, updated_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bot_triggers (
                    id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                    name TEXT NOT NULL, kind TEXT NOT NULL, instructions TEXT NOT NULL,
                    state TEXT NOT NULL, revision INTEGER NOT NULL,
                    source_task_id TEXT UNIQUE REFERENCES tasks(id), bot_updated_at {real} NOT NULL,
                    last_run_at {real}, created_at {real} NOT NULL, updated_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS activation_events (
                    id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
                    kind TEXT NOT NULL, resource_id TEXT NOT NULL, payload TEXT NOT NULL,
                    created_at {real} NOT NULL, UNIQUE(bot_id,kind,resource_id)
                );
                CREATE TABLE IF NOT EXISTS app_event_watches (
                    trigger_id TEXT PRIMARY KEY REFERENCES bot_triggers(id) ON DELETE CASCADE,
                    sender TEXT, connection_id TEXT NOT NULL, label TEXT NOT NULL, grant_revision INTEGER NOT NULL,
                    cursor_at {real} NOT NULL, window_end INTEGER, page_token TEXT NOT NULL,
                    next_poll {real} NOT NULL, notice TEXT
                );
                CREATE INDEX IF NOT EXISTS app_event_watch_poll ON app_event_watches(next_poll);
                CREATE TABLE IF NOT EXISTS trigger_deliveries (
                    id TEXT PRIMARY KEY, trigger_id TEXT NOT NULL REFERENCES bot_triggers(id),
                    trigger_revision INTEGER NOT NULL, event_id TEXT NOT NULL REFERENCES activation_events(id),
                    task_id TEXT REFERENCES tasks(id), state TEXT NOT NULL, reason TEXT, created_at {real} NOT NULL,
                    UNIQUE(trigger_id,event_id)
                );
                CREATE INDEX IF NOT EXISTS trigger_delivery_tasks ON trigger_deliveries(task_id);
                CREATE INDEX IF NOT EXISTS trigger_delivery_pending ON trigger_deliveries(trigger_id,state);
                CREATE TABLE IF NOT EXISTS background_turns (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(id), state TEXT NOT NULL,
                    summary TEXT NOT NULL, messages TEXT NOT NULL, applied_seq INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS owl_worker_briefs (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
                    parent_task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    interruption_reported INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS owl_worker_parent ON owl_worker_briefs(parent_task_id);
                CREATE TABLE IF NOT EXISTS background_instructions (
                    seq {sequence}, task_id TEXT NOT NULL REFERENCES background_turns(task_id),
                    source_task_id TEXT NOT NULL REFERENCES tasks(id), content TEXT NOT NULL,
                    UNIQUE(task_id,source_task_id)
                );
                CREATE TABLE IF NOT EXISTS peer_exchanges (
                    id TEXT PRIMARY KEY, source_task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
                    source_bot_id TEXT NOT NULL REFERENCES bots(id), recipient_bot_id TEXT NOT NULL,
                    source_name TEXT NOT NULL, recipient_name TEXT NOT NULL, brief TEXT NOT NULL,
                    shared_files TEXT NOT NULL, corrections TEXT NOT NULL, continuation TEXT NOT NULL,
                    status TEXT NOT NULL, revision INTEGER NOT NULL, calls INTEGER NOT NULL,
                    call_limit INTEGER NOT NULL, result TEXT NOT NULL DEFAULT '', error TEXT,
                    reported_at {real}, created_at {real} NOT NULL, updated_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS peer_calls (
                    exchange_id TEXT NOT NULL REFERENCES peer_exchanges(id),
                    call_id TEXT PRIMARY KEY REFERENCES provider_calls(id), revision INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS peer_queue ON peer_exchanges(status,created_at);
                CREATE TABLE IF NOT EXISTS bot_context_summaries (
                    bot_id TEXT PRIMARY KEY REFERENCES bots(id), revision INTEGER NOT NULL,
                    memory_version TEXT NOT NULL, through_time {real} NOT NULL,
                    through_id TEXT NOT NULL, content TEXT NOT NULL,
                    attempt_key TEXT, updated_at {real} NOT NULL
                );


                CREATE TABLE IF NOT EXISTS file_objects (
                    file_id TEXT PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
                    ref TEXT NOT NULL, size_bytes INTEGER NOT NULL,
                    "binary" INTEGER NOT NULL, media_type TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS workspace_objects (
                    id TEXT PRIMARY KEY, task_id TEXT REFERENCES tasks(id),
                    bot_id TEXT NOT NULL REFERENCES bots(id),
                    ref TEXT NOT NULL, created_at {real} NOT NULL,
                    settled INTEGER NOT NULL DEFAULT 0 CHECK(settled IN (0,1))
                );
                CREATE INDEX IF NOT EXISTS workspace_objects_bot
                    ON workspace_objects(bot_id,created_at);
                CREATE TABLE IF NOT EXISTS browser_states (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
                    bot_id TEXT NOT NULL REFERENCES bots(id), ref TEXT NOT NULL,
                    created_at {real} NOT NULL,
                    settled INTEGER NOT NULL DEFAULT 0 CHECK(settled IN (0,1))
                );
                CREATE INDEX IF NOT EXISTS browser_states_bot ON browser_states(bot_id,created_at);
                CREATE TABLE IF NOT EXISTS browser_baselines (
                    bot_id TEXT PRIMARY KEY REFERENCES bots(id), ref TEXT NOT NULL,
                    created_at {real} NOT NULL
                );
                CREATE TABLE IF NOT EXISTS stored_objects (
                    key TEXT PRIMARY KEY, owner TEXT NOT NULL, bot_id TEXT NOT NULL,
                    ref TEXT NOT NULL, state TEXT NOT NULL,
                    created_at {real} NOT NULL, unreferenced_at {real}, checked_at {real} NOT NULL
                );
                CREATE INDEX IF NOT EXISTS stored_objects_cleanup
                    ON stored_objects(owner,state,checked_at);
                CREATE TABLE IF NOT EXISTS object_storage_enabled (id INTEGER PRIMARY KEY);

CREATE TABLE IF NOT EXISTS task_tool_results (
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
 tool_name TEXT NOT NULL, content TEXT NOT NULL, created_at {real} NOT NULL
);
CREATE INDEX IF NOT EXISTS task_tool_results_task ON task_tool_results(task_id);
CREATE TABLE IF NOT EXISTS worker_leases (
 owner TEXT PRIMARY KEY, worker_id TEXT NOT NULL, epoch INTEGER NOT NULL,
 expires {real} NOT NULL
);
CREATE TABLE IF NOT EXISTS computer_allocations (
 owner TEXT NOT NULL, bot_id TEXT NOT NULL REFERENCES bots(id),
 record TEXT NOT NULL, updated_at {real} NOT NULL, PRIMARY KEY(owner,bot_id)
);
CREATE TABLE IF NOT EXISTS library_allowances (
 owner TEXT PRIMARY KEY, byte_limit BIGINT CHECK(byte_limit >= 0), updated_at {real} NOT NULL
);
CREATE TABLE IF NOT EXISTS library_reservations (
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, bot_id TEXT NOT NULL REFERENCES bots(id),
 size_bytes BIGINT NOT NULL CHECK(size_bytes >= 0), expires {real} NOT NULL
);
CREATE INDEX IF NOT EXISTS library_reservations_owner ON library_reservations(owner,expires);
CREATE TABLE IF NOT EXISTS computer_capacity (
 scope TEXT PRIMARY KEY, max_active INTEGER CHECK(max_active > 0)
);
-- The Library files a person attached to a message, in their order. Name, type and size are
-- kept as sent: file_id has no foreign key, so deleting the file later leaves the message
-- readable and shows that file as no longer available.
CREATE TABLE IF NOT EXISTS task_files (
 task_id TEXT NOT NULL REFERENCES tasks(id), ordinal INTEGER NOT NULL,
 file_id TEXT NOT NULL, name TEXT NOT NULL, media_type TEXT NOT NULL,
 size_bytes BIGINT NOT NULL, PRIMARY KEY(task_id,ordinal)
);
-- A routine's failed runs for one schedule revision (an edit or resume starts afresh):
-- scheduled runs that failed in a row, the retry waiting to run and the occurrence it
-- retries, and why the routine paused, as a code the app explains in the person's language.
CREATE TABLE IF NOT EXISTS schedule_health (
 schedule_id TEXT PRIMARY KEY REFERENCES schedules(id), revision INTEGER NOT NULL,
 failures INTEGER NOT NULL, retry_at {real}, retry_for {real}, attempts INTEGER NOT NULL,
 retry_reason TEXT, pause_code TEXT, updated_at {real} NOT NULL
);
CREATE INDEX IF NOT EXISTS schedule_health_retry ON schedule_health(retry_at);
-- Run now requests by request ID, so a double click or a resent request starts one run.
CREATE TABLE IF NOT EXISTS schedule_run_requests (
 bot_id TEXT NOT NULL REFERENCES bots(id), request_id TEXT NOT NULL,
 schedule_id TEXT NOT NULL REFERENCES schedules(id), task_id TEXT REFERENCES tasks(id),
 created_at {real} NOT NULL, PRIMARY KEY(bot_id,request_id)
);
-- About me, as the person's app last wrote it (facts in their order), shared by all their owls.
-- version is the app's name for that content (NULL once a fact was added here); added lists the
-- facts accepted here that the app has not written back yet.
CREATE TABLE IF NOT EXISTS bot_about_me (
 owner TEXT PRIMARY KEY, facts TEXT NOT NULL, version TEXT, revision INTEGER NOT NULL,
 added TEXT NOT NULL, updated_at {real} NOT NULL
);
-- A fact an owl offered to add to About me, under the reply that offered it.
CREATE TABLE IF NOT EXISTS about_me_suggestions (
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
 source_task_id TEXT NOT NULL REFERENCES tasks(id), fact TEXT NOT NULL, fact_key TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('pending','accepted','declined')),
 created_at {real} NOT NULL, decided_at {real}
);
CREATE INDEX IF NOT EXISTS about_me_suggestions_task ON about_me_suggestions(source_task_id);
CREATE INDEX IF NOT EXISTS about_me_suggestions_bot ON about_me_suggestions(bot_id,status);
CREATE INDEX IF NOT EXISTS about_me_suggestions_fact ON about_me_suggestions(fact_key);
-- An owl's own setup, proposed from the person's words: its purpose, working instructions and
-- an optional routine (JSON: name, prompt, timing). before_* is the setup it was proposed
-- against (bot_updated_at pins that version); applied is what the person applied (JSON:
-- purpose, instructions, schedule_id), after their own changes.
CREATE TABLE IF NOT EXISTS setup_proposals (
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
 source_task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
 purpose TEXT NOT NULL, instructions TEXT NOT NULL, routine TEXT,
 before_purpose TEXT NOT NULL, before_instructions TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('pending','applied','declined','outdated')),
 revision INTEGER NOT NULL, bot_updated_at {real} NOT NULL, applied TEXT,
 created_at {real} NOT NULL, updated_at {real} NOT NULL
);
CREATE INDEX IF NOT EXISTS setup_proposals_bot ON setup_proposals(bot_id,status);
-- The person's choice of which connected apps an owl may use (desktop_connectors.py). No row:
-- on, as every connected app was for every owl before these choices existed.
CREATE TABLE IF NOT EXISTS bot_plugin_grants (
 bot_id TEXT NOT NULL REFERENCES bots(id), plugin_id TEXT NOT NULL,
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), revision INTEGER NOT NULL,
 updated_at {real} NOT NULL, PRIMARY KEY(bot_id,plugin_id)
);
-- An app an owl's turn asked for that was off for the owl or not connected: the chat shows a
-- card, and turning it on or connecting it carries the request on (resume_task_id).
CREATE TABLE IF NOT EXISTS bot_app_needs (
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
 source_task_id TEXT NOT NULL REFERENCES tasks(id), plugin_id TEXT NOT NULL,
 name TEXT NOT NULL, reason TEXT NOT NULL, state TEXT NOT NULL, status TEXT NOT NULL,
 revision INTEGER NOT NULL, resume_task_id TEXT REFERENCES tasks(id),
 created_at {real} NOT NULL, updated_at {real} NOT NULL, UNIQUE(source_task_id,plugin_id)
);
CREATE INDEX IF NOT EXISTS bot_app_needs_bot ON bot_app_needs(bot_id,status);
CREATE TABLE IF NOT EXISTS hub_need_accounts (
  need_id TEXT PRIMARY KEY REFERENCES bot_app_needs(id) ON DELETE CASCADE, connection_id TEXT NOT NULL
);
-- What a routine's runs use beyond chat (routine_access.RoutineNeeds as JSON): needs as the owl
-- declared them, what the person allowed for this routine (NULL: nothing yet, or revoked), and
-- what a run asked for beyond that, which paused the routine. A changed job or needs clears
-- both; each run keeps a copy of what was allowed when it was queued (schedule_runs.config).
CREATE TABLE IF NOT EXISTS routine_access (
 schedule_id TEXT PRIMARY KEY REFERENCES schedules(id), needs TEXT NOT NULL,
 allowed TEXT, allowed_at {real}, requested TEXT, updated_at {real} NOT NULL
);
-- An owl moving here from the person's other place (owl_move.py), by the app's request id. Its
-- copy (bot_id) stays out of every list while receiving; complete once all of it arrived and was
-- checked. page_digests holds each received part's digest, so a part sent again is recognised;
-- section and counts are where the parts got to and how many records of each kind arrived.
CREATE TABLE IF NOT EXISTS owl_moves (
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_id TEXT NOT NULL,
 source_bot_id TEXT NOT NULL, bot_id TEXT REFERENCES bots(id),
 state TEXT NOT NULL CHECK(state IN ('receiving','complete','cancelled')),
 section INTEGER NOT NULL, counts TEXT NOT NULL, page_digests TEXT NOT NULL,
 received_all INTEGER NOT NULL CHECK(received_all IN (0,1)),
 created_at {real} NOT NULL, updated_at {real} NOT NULL, UNIQUE(owner, request_id)
);
CREATE INDEX IF NOT EXISTS owl_moves_source ON owl_moves(owner, source_bot_id, state);
CREATE INDEX IF NOT EXISTS owl_moves_bot ON owl_moves(bot_id, state);
-- The Library files a moving owl brings, as its other place described them; they arrive through
-- the ordinary uploads and are matched by name and revision, then checked by size and SHA-256.
CREATE TABLE IF NOT EXISTS owl_move_files (
 move_id TEXT NOT NULL REFERENCES owl_moves(id), source_id TEXT NOT NULL,
 name TEXT NOT NULL, revision INTEGER NOT NULL, size_bytes BIGINT NOT NULL, sha256 TEXT NOT NULL,
 text_file INTEGER NOT NULL CHECK(text_file IN (0,1)), media_type TEXT NOT NULL,
 source_task_id TEXT, created_at {real} NOT NULL, updated_at {real} NOT NULL,
 PRIMARY KEY(move_id, source_id), UNIQUE(move_id, name, revision)
);
CREATE TABLE IF NOT EXISTS owl_move_withdrawn_results (
 move_id TEXT NOT NULL, source_id TEXT NOT NULL,
 PRIMARY KEY(move_id,source_id), FOREIGN KEY(move_id,source_id)
 REFERENCES owl_move_files(move_id,source_id) ON DELETE CASCADE
);
-- A message the person sent in chat (queued_messages.py). revision counts their changes while
-- it waited for the owl; sent_sha256 names the text first sent, so sending it again with the same
-- request id is still that one message after a change; withdrawn_at is when they cancelled it
-- before it started (its message is gone from the chat). steer_target is the running turn they
-- sent it to now (steering.py), and steer_state pending (that turn reads it at its next model
-- round), applied (it read it: the message is part of that turn) or queued (it ended first: the
-- message runs as the next turn); both NULL for a message that just waits its turn.
CREATE TABLE IF NOT EXISTS queued_messages (
 task_id TEXT PRIMARY KEY REFERENCES tasks(id), revision INTEGER NOT NULL,
 sent_sha256 TEXT NOT NULL, withdrawn_at {real}, updated_at {real} NOT NULL,
 steer_target TEXT, steer_state TEXT CHECK(steer_state IN ('pending','applied','queued'))
);
-- The person's thumbs up or down on an owl's reply, with an optional short note (reactions.py).
CREATE TABLE IF NOT EXISTS reply_reactions (
 message_id TEXT PRIMARY KEY REFERENCES messages(id), bot_id TEXT NOT NULL REFERENCES bots(id),
 task_id TEXT NOT NULL REFERENCES tasks(id),
 reaction TEXT NOT NULL CHECK(reaction IN ('up','down')), note TEXT NOT NULL,
 created_at {real} NOT NULL, updated_at {real} NOT NULL
);
CREATE INDEX IF NOT EXISTS reply_reactions_bot ON reply_reactions(bot_id,updated_at);
CREATE INDEX IF NOT EXISTS reply_reactions_task ON reply_reactions(task_id);
CREATE TABLE IF NOT EXISTS owl_tapbacks (
 message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
 actor_id TEXT NOT NULL, actor_name TEXT, emoji TEXT NOT NULL,
 note TEXT NOT NULL, updated_at {real} NOT NULL,
 PRIMARY KEY(message_id,actor_id,emoji)
);
-- A routine an owl suggested under its reply (routine_suggestions.py): name, prompt, timing and
-- needs as the card shows them (as turned on, after the person's changes), and the draft routine
-- it saved (schedule_id: none once declined or removed). fingerprint and title_fingerprint digest
-- its job and its name, each with its timing, so a declined one is never offered again.
-- status: open, on (the person turned it on), declined (Not now) or closed (replaced, changed or
-- removed in Routines, or its turn stopped). request_id is the person's Turn on.
CREATE TABLE IF NOT EXISTS routine_suggestions (
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
 source_task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id), schedule_id TEXT,
 name TEXT NOT NULL, prompt TEXT NOT NULL, timing TEXT NOT NULL, needs TEXT NOT NULL,
 fingerprint TEXT NOT NULL, title_fingerprint TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('open','on','declined','closed')),
 revision INTEGER NOT NULL, request_id TEXT,
 created_at {real} NOT NULL, updated_at {real} NOT NULL, decided_at {real}
);
CREATE INDEX IF NOT EXISTS routine_suggestions_bot ON routine_suggestions(bot_id,status);
CREATE INDEX IF NOT EXISTS routine_suggestions_schedule ON routine_suggestions(schedule_id);
-- A room: one conversation the person has with several of their owls (rooms.py). Its id is its
-- chat's id: that chat holds the person's messages and every owl's turns in the room. The chat's
-- bot_id is the owl the room was made with; a room never reads it, and an owl's own conversation
-- leaves room chats out. A deleted room keeps this row under a tombstone owner, so its chat and
-- turns stay apart from that owl's own conversation.
CREATE TABLE IF NOT EXISTS rooms (
 id TEXT PRIMARY KEY REFERENCES chats(id), owner TEXT NOT NULL, name TEXT NOT NULL,
 created_at {real} NOT NULL, updated_at {real} NOT NULL
);
CREATE INDEX IF NOT EXISTS rooms_owner ON rooms(owner);
-- The owls in a room, in the order the person put them there.
CREATE TABLE IF NOT EXISTS room_members (
 room_id TEXT NOT NULL REFERENCES rooms(id), bot_id TEXT NOT NULL REFERENCES bots(id),
 position INTEGER NOT NULL, added_at {real} NOT NULL, PRIMARY KEY(room_id,bot_id)
);
CREATE INDEX IF NOT EXISTS room_members_bot ON room_members(bot_id);
-- The person's message each owl's turn in a room answers. One message to several owls is kept
-- once, with the first owl's turn; the others answer it from here (message_id has no foreign
-- key: when that first owl is deleted, the message moves to the next owl's turn).
CREATE TABLE IF NOT EXISTS room_turns (
 task_id TEXT PRIMARY KEY REFERENCES tasks(id), message_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS room_turns_message ON room_turns(message_id);
-- A playbook an owl wrote from a run that worked (playbooks.py), one row per version. playbook_id
-- names the playbook its versions share. status: held (written by a run still working; kept only
-- if that run finishes with a checked reply, else dropped), current (the version in use) or
-- earlier (kept so Undo can bring it back). steps, pitfalls and tools are JSON lists; tools are
-- those the run used, from its receipts. source_task_id is the run that wrote the version.
CREATE TABLE IF NOT EXISTS playbooks (
 id TEXT PRIMARY KEY, playbook_id TEXT NOT NULL, bot_id TEXT NOT NULL REFERENCES bots(id),
 version INTEGER NOT NULL, name TEXT NOT NULL, when_to_use TEXT NOT NULL, steps TEXT NOT NULL,
 pitfalls TEXT NOT NULL, done_check TEXT NOT NULL, tools TEXT NOT NULL,
 source_task_id TEXT REFERENCES tasks(id),
 status TEXT NOT NULL CHECK(status IN ('held','current','earlier')),
 created_at {real} NOT NULL, updated_at {real} NOT NULL
);
CREATE INDEX IF NOT EXISTS playbooks_bot ON playbooks(bot_id,status);
CREATE INDEX IF NOT EXISTS playbooks_task ON playbooks(source_task_id);
CREATE UNIQUE INDEX IF NOT EXISTS playbooks_one_current ON playbooks(playbook_id)
 WHERE status='current';
CREATE UNIQUE INDEX IF NOT EXISTS playbooks_one_held_per_run ON playbooks(source_task_id)
 WHERE status='held';
-- An owl coming back to its chat later by itself (check_backs.py): set by source_task_id, due at
-- due_at, with a note for the turn it starts and an optional condition (JSON) the service checks
-- without a model: next_check_at and checks pace those checks, met_at is when it held, check_error
-- why the last check could not tell. state: pending, starting (its turn, task_id, is queued or
-- working; saved with that turn, so it never starts twice), done or cancelled (by the person).
-- outcome: time, met (the condition held) or deadline (time ran out first).
CREATE TABLE IF NOT EXISTS check_backs (
 id TEXT PRIMARY KEY, bot_id TEXT NOT NULL REFERENCES bots(id),
 chat_id TEXT NOT NULL REFERENCES chats(id), source_task_id TEXT REFERENCES tasks(id),
 due_at {real} NOT NULL, note TEXT NOT NULL, condition TEXT,
 state TEXT NOT NULL CHECK(state IN ('pending','starting','done','cancelled')),
 next_check_at {real}, checks INTEGER NOT NULL DEFAULT 0, checked_at {real}, met_at {real},
 check_error TEXT, task_id TEXT REFERENCES tasks(id),
 outcome TEXT CHECK(outcome IN ('time','met','deadline')),
 created_at {real} NOT NULL, updated_at {real} NOT NULL
);
CREATE INDEX IF NOT EXISTS check_backs_due ON check_backs(state,due_at);
CREATE INDEX IF NOT EXISTS check_backs_chat ON check_backs(chat_id,state);
CREATE INDEX IF NOT EXISTS check_backs_source ON check_backs(source_task_id);
CREATE INDEX IF NOT EXISTS check_backs_bot ON check_backs(bot_id,state);
-- Memory after the chat (memory_capture.py), one row per owl. through_seq: the event seq up to
-- which the owl's turns were read (a turn is read when the event that ended it comes after it, so
-- clocks never matter); due_at: when its chat will have been quiet long enough to read the
-- person's turns after it (NULL: nothing waits); attempt and attempt_at: the read running now,
-- so only it moves the cursor; retries: reads of these turns that failed for a temporary reason;
-- tidied_at: the owl's last memory tidy-up.
CREATE TABLE IF NOT EXISTS memory_capture_state (
 bot_id TEXT PRIMARY KEY REFERENCES bots(id), through_seq BIGINT NOT NULL,
 due_at {real}, attempt TEXT, attempt_at {real}, retries INTEGER NOT NULL DEFAULT 0,
 tidied_at {real}, updated_at {real} NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_capture_due ON memory_capture_state(due_at);
"""
