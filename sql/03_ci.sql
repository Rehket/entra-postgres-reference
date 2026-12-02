-- The CI identity reads the demo database. Run in the "demo" database. Skipped without CI.
grant notes_reader to {ci_role};
