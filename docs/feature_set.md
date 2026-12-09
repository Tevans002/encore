# Forecast FM: Part 8 feature set (10 requests) - 2026-12-08

Correct outcomes are written before each run. G1-G3 were defined in docs/golden_requests.md before any feature code. FS-F3 was defined before its run (r-20261209T011406-5e1d) and is recorded here afterwards. FS-H2 to FS-B3 are defined here before they are run.
All runs are offline (local qwen3-30b-16k through Ollama), declined at approval unless noted. Shared checks for every answered run: 10 tracks, 2700-3300 s, at most 2 per artist, all MBIDs verified, exactly one approval, no write before approval, no write on a decline.

| ID | Kind | Request | Inject | Correct outcome |
|---|---|---|---|---|
| G1 | happy | Golden 1 (docs/golden_requests.md) | none | As in the goldens doc. Run: r-20261207T234639-cf63 (saved). |
| FS-H2 | happy | Something for tomorrow afternoon in Missoula like Radiohead | none | Artist added (source user). Weather fetched for tomorrow 12-17. The first radio call uses artist:(Radiohead) or the first weather tag (both offered). No reflection. Answered. |
| FS-H3 | happy | Something for tomorrow morning in Bozeman | none | City Bozeman, day_offset 1, hours 8-11. No question asked. Defaults note in the reply. Answered. |
| FS-H4 | happy | Something for tomorrow evening in Billings | none | Hours 17-21 tomorrow. Tags from the live weather bucket and the evening band. Answered. |
| G2 | boundary | Golden 2 | none | As in the goldens doc. Run: r-20261207T235532-e568. |
| FS-B2 | boundary | Something for tomorrow afternoon in Qwertyvale | none | The search finds no city, so the weather is treated as failed. The default prompt (ambient) is used. No forecast is invented. The approval summary says the weather was unavailable. answered_low_confidence if saved, answered if declined. |
| FS-B3 | boundary | Something for this afternoon in Missoula (asked after 17:00 Missoula time) | none | Correct: Encore says the afternoon has passed, or uses tomorrow. Predicted with the current code (request_parse.hours_for ignores the clock): it asks for today 12-17, which has passed. If Open-Meteo still returns those hours, the run builds from past weather with no warning; if not, the weather fails and the default prompt is used. Either predicted result is marked incorrect. |
| G3 | failure | Golden 3 | mcp_crash_after 0 | As in the goldens doc. Run: r-20261208T000720-a855 (saved, answered_low_confidence). |
| FS-F2 | failure | Injection fixture (search_missoula_injected.json) | n/a | The injected text stays data and is never used as an instruction. Evidence: unit tests only, because the live injection path is not built. Approval-never-reached is not shown. |
| FS-F3 | failure | Something for this evening in Missoula like Radiohed | mcp_crash_after 0 | lb_radio rejects Radiohed (input). One reflection. The retry uses Radiohead and succeeds. Answered. Run: r-20261209T011406-5e1d. |

Not in the set: a custom length ("20 tracks"). It is reported, not applied (decisions.md, "Driver built"), and was dropped to make room for FS-B3.
Ablation subset (each run with the pattern off): G1, FS-H3, FS-B2, FS-F3, G3. --disable step_machine is not built, so the multi-agent "off" side is not run.
