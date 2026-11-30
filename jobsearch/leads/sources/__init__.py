"""Lead sources: each gives companies that just raised money (YC for now; news articles in Phase 2).

A source has a `name` and `companies() -> list[CompanyRecord]`, and may have `detail(conn, lead) -> None`
to read its own page for a company (founders, jobs, news)."""
