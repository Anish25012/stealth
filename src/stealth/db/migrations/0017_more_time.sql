-- The last day a company has to reply because the person confirmed their request themselves, with
-- the link it emailed: 14 days from the day they said so. No formal complaint goes before it has
-- passed. Empty for most, and cleared when the request goes again.
ALTER TABLE cases ADD COLUMN more_time_until TEXT;
