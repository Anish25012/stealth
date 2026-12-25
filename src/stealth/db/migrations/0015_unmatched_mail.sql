-- An email that was about no company may be about one later: a company added since then, or one
-- found to answer from another address. For those, a fingerprint of what there was to match it
-- against: once that changes they are read again. NULL for the rest, which are read only once.
ALTER TABLE unreadable_mail ADD COLUMN matched_against TEXT;
-- Nobody noted which were which until now, so all of them are read once more.
UPDATE unreadable_mail SET matched_against = '';
