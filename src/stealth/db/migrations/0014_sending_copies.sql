-- The email itself, for an email about another address, or from one, while it is being sent. If
-- the person has to say whether it went, its copy can still be filed. Cleared once that's known.
ALTER TABLE email_followup ADD COLUMN raw BLOB;
ALTER TABLE sender_request ADD COLUMN raw BLOB;
