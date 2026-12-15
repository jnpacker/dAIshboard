# Today's Usage Component

## Purpose

Show daily OpenCode usage and selected-month costs in the dashboard's
collapsible Today's Usage card, including progress against fixed spending
targets.

## Sources

- `public/index.html`: `#card-today`, daily usage host, and monthly costs section.
- `public/app.js`: `fetchCosts`, `renderCosts`, `renderToday`,
  `todaySummaryHtml`, `dailyUsageTone`, and `monthlyUsageTone`.
- `public/style.css`: `.usage-day`, `.usage-month`, and `.cost-budget-stat`.
- `server.py`: `RequestHandler._serve_history` serves `GET /api/costs`.
- `store.py`: `Store.today_usage` and `Store.month_summary`.
- `tests/test_dashboard.py`: usage budget threshold assertions.
- `tests/browser/usage-budget.html`: browser regression checks for thresholds
  and rendered budget states.

## Behavior

- The 7-day trend includes each day's cost. Bar width remains relative to the
  highest cost in that 7-day window; color represents progress against the
  daily target instead.
- The daily target is fixed at **$13**, derived from the **$300 monthly
  allotment divided by 23 average workdays**. A daily bar is green below
  $11.70, amber from $11.70 through $14.30 inclusive, and red above $14.30.
  The collapsed daily summary uses the same status. Tooltips identify the
  $13 target and the amber/red boundaries.
- The monthly cost card compares its selected month's total with a fixed
  **$300 allotment**. Its progress bar is green below $270, amber from $270
  through $285 (10% to more than 5% remaining), and red at $285 or more.
  Width is capped at 100% when spending reaches or exceeds the allotment;
  adjacent text identifies the allotment and remaining or over-budget amount,
  and its tooltip explains the amber/red boundaries.
- The collapsed card's month summary follows the month selected in the monthly
  pager. The expanded trend row continues to show the current month's
  month-to-date total and identifies it as such in its tooltip.
- Spend totals come from message usage metadata and are grouped by local
  calendar day/month. The UI does not read or persist message content.

## API and data

`GET /api/costs?month=YYYY-MM` returns the selected month's `total_cost` and
breakdowns, the current month key, and a `today` section containing daily
totals, recent days, and current month-to-date usage. The optional `month`
parameter is validated as `YYYY-MM`; omitting it selects the current local
month. This UI change introduces no endpoint or response-schema changes.

## Failure handling

If usage history cannot be fetched, the daily card and monthly costs section
show their existing unavailable states. While the current run's usage history
backfill is incomplete, the card keeps its existing collection notice; budget
colors reflect the available totals and do not imply history is complete.

## Acceptance checks

- Verify daily color boundaries at $11.70 and $14.30, plus values just below
  and above those boundaries.
- Verify monthly color boundaries at $270 and $285, including over-budget
  spending and the capped bar width.
- Page across months and confirm the monthly meter and collapsed summary use
  the selected month's total while the trend-row label remains current
  month-to-date.
- Run `make check`; use the browser fixture for rendered boundary checks when
  a browser is available.
