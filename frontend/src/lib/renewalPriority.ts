import type { UpcomingRenewal } from '@/types';
/** Rank renewals by the nearest actionable contractual deadline. */
export function priorityForRenewal(r: UpcomingRenewal): { rank: number; label: string; reason: string } {
  const notice = r.autoRenew ? r.daysUntilNoticeDeadline : null;
  if (notice != null && notice < 0) return { rank: 0, label: 'Act now', reason: `Notice deadline passed ${Math.abs(notice)} days ago` };
  if (notice != null && notice <= 30) return { rank: 1, label: 'Act now', reason: notice === 0 ? 'Notice deadline is today' : `Notice due in ${notice} days` };
  if (r.daysUntilRenewal <= 30) return { rank: 2, label: 'Act now', reason: `Renewal in ${r.daysUntilRenewal} days` };
  if (r.autoRenew && notice == null && r.daysUntilRenewal <= 120) return { rank: 3, label: 'Review notice terms', reason: 'Notice deadline is unknown' };
  if ((notice != null && notice <= 90) || r.daysUntilRenewal <= 90) return { rank: 4, label: 'Prepare', reason: notice != null && notice < r.daysUntilRenewal ? `Notice due in ${notice} days` : `Renewal in ${r.daysUntilRenewal} days` };
  return { rank: 5, label: 'Plan ahead', reason: `Renewal in ${r.daysUntilRenewal} days` };
}
