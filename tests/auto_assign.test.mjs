import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

// Exercise the actual inline github-script with in-memory GitHub responses.
const workflow = readFileSync(new URL('../.github/workflows/auto_assign.yml', import.meta.url), 'utf8');
const script = workflow.match(/script: \|\n((?: {12}.*\n|\n)+)/)[1];
const AsyncFunction = (async () => {}).constructor;
const assign = new AsyncFunction('context', 'github', 'core', script);

async function simulate({ branch = 'fix', links = [], changes = {}, extra = [] } = {}) {
  const run = {
    head_repository: { id: 42, owner: { login: 'contributor' } },
    head_branch: branch, head_sha: 'abc', pull_requests: links,
  };
  const pr = {
    number: 7, head: { repo: { id: 42 }, ref: branch, sha: 'abc' },
    user: { login: 'contributor' }, assignees: [], requested_reviewers: [], labels: [],
    ...changes,
  };
  const repo = { owner: 'barneyonline', repo: 'ha-energy-planner' };
  const calls = [];
  const github = {
    paginate: async (endpoint, params) => {
      assert.equal(endpoint, 'list');
      assert.equal(params.head, 'contributor:' + branch);
      assert.equal(params.state, 'open');
      return [pr, ...extra.map(fields => ({ ...pr, ...fields }))];
    },
    rest: {
      issues: { addAssignees: async params => calls.push(params) },
      pulls: { list: 'list', requestReviewers: async params => calls.push(params) },
    },
  };
  await assign({ repo, payload: { workflow_run: run } }, github, { notice() {} });
  return calls;
}

const target = { owner: 'barneyonline', repo: 'ha-energy-planner' };
const assignment = { ...target, issue_number: 7, assignees: ['barneyonline'] };
const review = { ...target, pull_number: 7, reviewers: ['barneyonline'] };

test('resolve a fork without links or select the linked PR among multiple bases', async () => {
  assert.deepEqual(await simulate(), [assignment, review]);
  assert.deepEqual(await simulate({ links: [{ number: 7 }], extra: [{ number: 8 }] }), [assignment, review]);
});

test('ignore stale, unrelated and ambiguous PRs', async () => {
  for (const options of [
    { extra: [{ number: 8 }] },
    { links: [{ number: 8 }] },
    ...[{ sha: 'old' }, { repo: { id: 99 } }, { repo: null }, { ref: 'other' }].map(fields => ({
      changes: { head: { repo: { id: 42 }, ref: 'fix', sha: 'abc', ...fields } },
    })),
  ]) assert.deepEqual(await simulate(options), []);
});

test('skip self-review, managed reviews and existing requests', async () => {
  const user = { login: 'barneyonline' };
  for (const changes of [{ user }, { labels: [{ name: 'automation/hal' }] }, { requested_reviewers: [user] }]) {
    assert.deepEqual(await simulate({ changes }), [assignment]);
  }
  assert.deepEqual(await simulate({ branch: 'codex/issue-42' }), [assignment]);
  assert.deepEqual(await simulate({ changes: { assignees: [user] } }), [review]);
});

test('scheduled recovery assigns only missing PRs without requesting reviews', async () => {
  const calls = [];
  const github = {
    paginate: async () => [{ number: 7, assignees: [] }, { number: 8, assignees: [{ login: 'barneyonline' }] }],
    rest: { pulls: { list: 'list' }, issues: { addAssignees: async params => calls.push(params) } },
  };
  await assign({ repo: target, eventName: 'schedule', payload: {} }, github, {});
  assert.deepEqual(calls, [assignment]);
});
