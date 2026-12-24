/** The NFL weeks one recap covers. A two-week playoff round is one recap,
 *  saved under its last week, so "Week 17" alone would misname it. */
export interface RecapPeriod {
  week: number;
  nfl_weeks?: number[] | null;
  playoff_round?: number | null;
}

export function periodLabel({ week, nfl_weeks }: RecapPeriod): string {
  if (!nfl_weeks || nfl_weeks.length < 2) return `Week ${week}`;
  return `Weeks ${Math.min(...nfl_weeks)}–${Math.max(...nfl_weeks)}`;
}
