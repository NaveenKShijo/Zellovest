import { test } from 'node:test';
import assert from 'node:assert/strict';
import { forecastWindow } from '../src/lib/syntheticForecastWindows.ts';

test('assigns each upcoming renewal to one window, including the boundaries', () => {
  for (const [days, expected] of [[-1, null], [0, 30], [30, 30], [31, 60], [60, 60], [61, 90], [90, 90], [91, 120], [120, 120], [121, null]]) {
    assert.equal(forecastWindow(days), expected);
  }
  assert.equal(forecastWindow(Number.NaN), null);
});
