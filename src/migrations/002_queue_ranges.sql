-- Worker reports hold the writer lock while expiring old terminal jobs.
CREATE INDEX jobs_retention ON jobs(status, accessed);
-- Read the last day of completions without fetching large cached embeddings.
CREATE INDEX jobs_recent_results ON jobs(status, finished, worker, attempt_started, created)
WHERE status = 'done' AND attempt_started IS NOT NULL;
