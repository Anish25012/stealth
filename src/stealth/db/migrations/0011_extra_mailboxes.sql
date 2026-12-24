CREATE TABLE extra_mailbox (
    address TEXT PRIMARY KEY COLLATE NOCASE,
    provider TEXT NOT NULL,
    smtp_host TEXT,
    smtp_port INTEGER,
    smtp_security TEXT,
    imap_host TEXT,
    imap_port INTEGER,
    imap_security TEXT,
    username TEXT,
    added_at TEXT NOT NULL
);

CREATE TABLE sender_request (
    case_id INTEGER NOT NULL REFERENCES cases (id),
    address TEXT NOT NULL COLLATE NOCASE,
    state TEXT NOT NULL CHECK (state IN ('queued','sending','sent','skipped')),
    queued_at TEXT NOT NULL,
    sent_at TEXT,
    PRIMARY KEY (case_id, address)
);
