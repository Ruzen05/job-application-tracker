CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    role_title TEXT NOT NULL,
    ats_platform TEXT NOT NULL DEFAULT 'Direct',
    status TEXT NOT NULL CHECK (
        status IN ('applied', 'screening', 'interview', 'offer', 'rejected', 'withdrawn')
    ),
    location TEXT NOT NULL DEFAULT '',
    job_url TEXT NOT NULL DEFAULT '',
    applied_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_applications_company_role
    ON applications (LOWER(company), LOWER(role_title));

CREATE INDEX IF NOT EXISTS idx_applications_status
    ON applications (status);

CREATE TABLE IF NOT EXISTS application_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    old_status TEXT,
    new_status TEXT NOT NULL,
    source TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    occurred_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_application_events_app_id
    ON application_events (application_id, id);

CREATE TABLE IF NOT EXISTS processed_emails (
    email_hash TEXT PRIMARY KEY,
    message_id TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    detected_status TEXT NOT NULL,
    processed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_processed_emails_message_id
    ON processed_emails (message_id);
