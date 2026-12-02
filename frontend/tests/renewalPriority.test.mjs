import { test } from 'node:test';
import assert from 'node:assert/strict';
import { priorityForRenewal } from '../src/lib/renewalPriority.ts';

test('prioritizes notice deadlines and flags missing notice terms', () => {
  const renewal = { autoRenew: true, daysUntilRenewal: 120, daysUntilNoticeDeadline: 5 };
  assert.equal(priorityForRenewal(renewal).rank, 1);
  assert.equal(priorityForRenewal({ ...renewal, daysUntilNoticeDeadline: -2 }).rank, 0);
  assert.equal(priorityForRenewal({ ...renewal, daysUntilNoticeDeadline: null }).label, 'Review notice terms');
  assert.equal(priorityForRenewal({ ...renewal, autoRenew: false, daysUntilNoticeDeadline: -2 }).label, 'Plan ahead');
});
