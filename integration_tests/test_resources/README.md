# integration_tests/test_resources

Drop a copy of the DR2 survey export here as `V_DR2_SEARCH_*.xlsx` (the
tests glob for that prefix and use the lexicographically latest match).
The file is gitignored to keep the repo free of DR2 PII and payload data.

The integration tests skip themselves when the file is missing, so an
empty resources directory is a valid state.
