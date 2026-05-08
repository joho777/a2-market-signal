# Demo Checklist

## Preflight

- `docker compose ps` shows `db` healthy
- `.env` is populated; `FRED_API_KEY` and `OPENAI_API_KEY` are not left as `PLACEHOLDER` values if you want the full live pipeline
- `curl $LOCAL_BASE_URL/models` returns HTTP 200
- `python -m app.db.init_db` reports the schema is applied
- `python check_pipeline.py` passes all checks, or only fails on intentionally placeholder API keys

## Demo run - fixture mode (no live sources, no API costs)

```bash
python run_daily.py --use-fixtures --stage load_sources
python -c "from app.utils.fixtures import load_fixtures_into_db; load_fixtures_into_db()"
python -m app.extractors.validate_facts
# Expected output: 3 facts validated, 1 rejected (quote not found), 1 flagged_stale
```

## Demo run - live mode

```bash
python run_daily.py
```

Expected outputs:

- `data/briefings/<date>-brief.md`
- `data/verification/<date>-verification.md`
- a new `briefings` table row for the run date

## Fail-closed verification

- Show that the bad-quote fixture is rejected by `python -m app.extractors.validate_facts`.
- Show that a placeholder `OPENAI_API_KEY` makes the `verify_facts` stage fail, downstream stages skip, and no briefing is published.
- Show that GPT JSON containing hallucinated `fact_ids` is rejected by `gpt_finalize`.

## Known limitations

- SEMCOG sources are disabled pending browser scraper work (`TDHC-59`).
- Michigan.gov is disabled pending per-source user-agent override support (`TDHC-59`).
- 5 of 11 enabled HTML sources occasionally return `404` because upstream URLs change; the pipeline handles those failures cleanly.
- Local LLM extraction can time out on documents longer than 10000 characters; chunking helps but is not perfect.
- PDF table extraction uses `pdfplumber` only today; `camelot` remains a future improvement for complex tables.
- There is no real Beehiiv, Ghost, or Substack integration yet; delivery is an email stub only.

## Next-step backlog

- `TDHC-59`: per-source user-agent override + SEMCOG browser scraper
- Beehiiv/Ghost/Substack integration (post-MVP)
- Dashboard for `pipeline_runs` visualization
- Neighborhood-level reports (Burns Park, Kerrytown, etc.)
- Sponsor slot insertion in briefing template
- Source expansion (Detroit-area boards, university development, transit)
- Pipeline monitoring + alerting
- Production scheduling (cron on DGX)
