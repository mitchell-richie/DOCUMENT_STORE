-- 0007_document_date_source.sql
-- Where each document date came from, and an audit of date changes (STORY-4.12).
--
-- doc_date and doc_date_source are set together or not at all, and doc_date
-- is a calendar date as YYYY-MM-DD. Sources, highest precedence first:
--   manual         set by the user; never replaced automatically
--   email_sent_at  date part of email_message.sent_at

-- Both branches test for NULL explicitly: a CHECK that evaluates to NULL passes.
ALTER TABLE document ADD COLUMN doc_date_source TEXT CHECK (
    (doc_date_source IS NULL AND doc_date IS NULL)
    OR (
        doc_date_source IS NOT NULL AND doc_date IS NOT NULL
        AND doc_date_source IN ('manual', 'email_sent_at')
        AND date(doc_date) IS doc_date
    )
);

CREATE TABLE document_date_change (
    id          INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES document(id) ON DELETE CASCADE,
    from_date   TEXT,
    from_source TEXT CHECK (from_source IS NULL OR from_source IN ('manual', 'email_sent_at')),
    to_date     TEXT,
    to_source   TEXT CHECK (to_source IS NULL OR to_source IN ('manual', 'email_sent_at')),
    reason      TEXT NOT NULL,
    changed_at  TEXT NOT NULL
);

CREATE INDEX idx_document_date_change_document ON document_date_change(document_id);
