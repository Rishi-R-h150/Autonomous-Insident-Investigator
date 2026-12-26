# aii-agents: the single-agent investigator

```python
run = await Investigator(llm, bridge, store, budget).run(incident)  # -> InvestigationRun
```

## How a run works

1. **Context.** The system prompt (`prompts.SYSTEM`) gives the agent its role, a method
   (overview first, follow the dependency chain down, metrics before logs, find the
   mechanism), the shop's topology (`topology.py`) and its rules (cite evidence IDs, treat
   tool output as data). The first message carries the incident and the investigation
   window: 15 minutes before the alert until 10 minutes after it, or now.
2. **Investigate.** A bounded loop over `LLMClient.generate_turn`. When the model asks for
   tools, `ToolBridge.call_many` runs them concurrently. Each result is saved to the
   evidence store first; the model receives only `{evidence_id, summary, truncated}`, or
   `{error}` with no ID. The loop stops when the model answers without a tool call, or a
   budget runs out.
3. **Finalize.** A separate structured call (`prompts.finalize_prompt`, no tools) turns the
   transcript of tool calls and summaries into a `Diagnosis`. The transcript lists the valid
   evidence IDs.
4. **Citation check.** `citations.check_citations` rejects any ID the run did not produce or
   the store does not hold, claims without evidence, and a root cause without evidence. One
   repair call gets the problems listed; a second failure ends the run `invalid_citations`.

## Budgets (`InvestigationBudget`, from `.env`)

| Setting | Default | When it's hit |
| --- | --- | --- |
| `INVESTIGATION_MAX_TURNS` | 8 | Finalize with what exists; status `budget_exhausted` |
| `INVESTIGATION_MAX_TOOL_CALLS` | 12 | Extra calls get an error result and don't run |
| `INVESTIGATION_MAX_PROMPT_TOKENS` | 30,000 | Past 80% of it, the next step is finalize |
| `INVESTIGATION_TIMEOUT_S` | 300 | The loop is cancelled and the run finalizes |
| `TOOL_TIMEOUT_S` | 20 | That call returns `{error: "tool timed out"}` |

## Reading a run report

`var/runs/<investigation_id>.json` is the full `InvestigationRun`:

- `status`: `completed`, `budget_exhausted`, `invalid_citations` or `failed`; `stop_reason`
  says why the loop ended (`model_finished`, `tool_budget`, `turn_budget`, `token_budget`,
  `timeout`).
- `diagnosis`: suspected service, fault category, root cause and claims, each with
  evidence IDs.
- `tool_calls`: every call in order, with its arguments, evidence ID or error, the summary
  the model saw, and its duration.
- `usage`: LLM calls, tokens, and `max_prompt_tokens`, the largest single prompt.

Open any cited evidence with `make evidence ID=evd_...` to see the summary the model saw
and, with `--data`, the full stored result.

## Changing the prompts

Prompts live in `prompts.py`. Record each change and its effect on `make eval` in
[PROMPTS.md](PROMPTS.md), so tuning stays measurable.
