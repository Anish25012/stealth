-- Emails that couldn't be fetched, or kept, when a check came to them. After a few checks one is
-- set aside, and the person is told to look at it in their own mailbox: until then, what is
-- needed to find it there. Cleared once they have.
CREATE TABLE stuck_mail (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE, -- as in unreadable_mail: the mailbox's name for it, or its sha256
    mailbox TEXT NOT NULL,
    case_id INTEGER REFERENCES cases (id), -- the company it says it's about
    sender TEXT NOT NULL DEFAULT '',
    dated TEXT NOT NULL DEFAULT '',
    first_tried TEXT NOT NULL,
    last_tried TEXT NOT NULL,
    tries INTEGER NOT NULL DEFAULT 1,
    set_aside_at TEXT,
    looked_at TEXT
);
