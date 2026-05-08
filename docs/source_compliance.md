# Source Compliance

## Public-source-only policy

This project only ingests publicly accessible sources that can be fetched without authentication, payment, or access-control circumvention.

Allowed source types in the MVP include public HTML pages, RSS feeds, public PDFs, and public APIs such as FRED or Freddie Mac PMMS.

We will scrape public-government, public-institutional, and public-publisher pages when the source is openly accessible and compatible with the rest of this policy.

We will not ingest private portals, broker-only systems, subscriber-only feeds, or any source whose access model conflicts with the project's fail-closed and public-source-only rules.

## Hard prohibitions

- No MLS, IDX, or licensed-broker-only data sources
- No paywalled content (NYT, WSJ, locked Substacks, etc.)
- No CAPTCHA bypass
- No login/auth-protected pages
- No copyright-violating reproduction of full article bodies

## robots.txt policy

We respect `robots.txt` where applicable. This MVP does not crawl sites; it fetches only the registered source URL. If a source disallows our path, that source is disabled rather than scraped anyway.

## User-agent policy

The fetch user-agent is `Mozilla/5.0 (compatible; A2MarketSignal/0.1; +contact: joho777@github)`. We self-identify on every request.

## Rate limits

The current MVP performs a single fetch per source per day. We do not crawl, recurse, or probe additional paths beyond the configured source URL.

## Attribution rules

Every fact in the briefing MUST cite a source URL. Quotes of 25 words or fewer are preferred for fair-use discipline. Full article text is never republished in the briefing or verification outputs.

## Geographic labeling rules

National, regional, state, and local data must be labeled at the level actually represented by the source. National FRED or PMMS data must not be presented as Ann Arbor data unless the copy explicitly says it is national context.

## Source compliance review checklist

For each new source:

1. Verify that the source is publicly accessible.
2. Check `robots.txt` for the configured path.
3. Read the terms of service for scraping or automated-access clauses.
4. Confirm that no login or other authentication is required.
5. Add a `notes` entry in `config/sources.yaml` documenting the compliance review.

## Flagging unknown sources

The `notes` field in `config/sources.yaml` MUST record the compliance review status for each source. Any source whose `notes` contains the exact string `TODO compliance review` should remain `enabled: false` until that review is completed.
