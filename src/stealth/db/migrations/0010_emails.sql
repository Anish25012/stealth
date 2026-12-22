CREATE TABLE email_check (
    address TEXT PRIMARY KEY COLLATE NOCASE,
    added_at TEXT NOT NULL,
    verified_at TEXT,
    code_hash TEXT,
    code_salt TEXT,
    code_sent_at TEXT,
    code_tries INTEGER NOT NULL DEFAULT 0,
    sends_window_start TEXT,
    sends_in_window INTEGER NOT NULL DEFAULT 0
);

-- A rolling limit needs the individual times, even after confirmation or removal.
CREATE TABLE email_code_send (
    address TEXT NOT NULL COLLATE NOCASE,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (address, sent_at)
);

CREATE TABLE email_followup (
    case_id INTEGER NOT NULL REFERENCES cases (id),
    address TEXT NOT NULL COLLATE NOCASE,
    state TEXT NOT NULL CHECK (state IN ('queued', 'sending', 'sent', 'skipped')),
    queued_at TEXT NOT NULL,
    sent_at TEXT,
    PRIMARY KEY (case_id, address)
);
