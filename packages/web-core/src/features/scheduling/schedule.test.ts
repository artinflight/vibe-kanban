import assert from 'node:assert/strict';
import test from 'node:test';
import { scheduleInstant } from './schedule';

test('Eastern Time preserves seconds and follows daylight saving', () => {
  assert.equal(
    scheduleInstant('2027-01-15T08:45:17', 'America/New_York'),
    Date.parse('2027-01-15T13:45:17Z')
  );
  assert.equal(
    scheduleInstant('2027-07-15T08:45:17', 'America/New_York'),
    Date.parse('2027-07-15T12:45:17Z')
  );
  assert.equal(
    scheduleInstant('2027-07-15T08:45:17', 'Etc/GMT+5'),
    Date.parse('2027-07-15T13:45:17Z')
  );
});

test('a missing or repeated Eastern hour is rejected', () => {
  assert.throws(
    () => scheduleInstant('2027-03-14T02:30', 'America/New_York'),
    /is skipped/
  );
  assert.throws(
    () => scheduleInstant('2027-11-07T01:30', 'America/New_York'),
    /occurs twice/
  );
});

test('invalid dates and timezones are rejected', () => {
  assert.throws(() => scheduleInstant('2027-02-31T12:00', 'UTC'));
  assert.throws(() => scheduleInstant('2027-01-01T12:00', 'invalid'));
});
