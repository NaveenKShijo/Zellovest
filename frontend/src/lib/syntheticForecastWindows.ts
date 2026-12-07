/** Return the upcoming renewal section for a day count, or null outside the dashboard. */
export function forecastWindow(days: number): 30 | 60 | 90 | 120 | null {
  if (!Number.isInteger(days) || days < 0 || days > 120) return null;
  if (days <= 30) return 30;
  if (days <= 60) return 60;
  if (days <= 90) return 90;
  return 120;
}
