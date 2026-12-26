-- Emails Stealth can't read: only a fingerprint of each, so that later checks pass it by without
-- trying again. The newest few thousand are kept (see inbox/processor.py).
CREATE TABLE unreadable_mail (
    id INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL UNIQUE,
    mailbox_id TEXT NOT NULL DEFAULT '', -- the mail provider's own name for it, where it has one
    seen_at TEXT NOT NULL
);
