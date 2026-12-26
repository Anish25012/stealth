-- An email that is on its way: noted before it goes, and removed in the same step as the record
-- that it went. One left here was being sent when Stealth stopped, or never got an answer from
-- the mail server: it may have gone, so it is never sent again unless the person says so.
CREATE TABLE delivery (
    case_id INTEGER PRIMARY KEY REFERENCES cases (id),
    kind TEXT NOT NULL,        -- how the email is filed: request, response, chase...
    what TEXT NOT NULL,        -- what it does to the case once it has gone
    actor TEXT NOT NULL,
    case_status TEXT NOT NULL, -- the case as it was
    case_round INTEGER NOT NULL,
    message_id TEXT NOT NULL,
    raw BLOB NOT NULL,         -- the email itself, for the case's file
    started_at TEXT NOT NULL
);
