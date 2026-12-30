// Fully synthetic HTTP/WebSocket fixtures; no production requests or inference.
// VK_EXPECT_BUG=1 replays the immutable pre-fix assets with a simulated keyboard.
import fs from 'node:fs/promises';
import assert from 'node:assert/strict';
const output = process.env.VK_TEST_OUTPUT;
const base = process.env.VK_TEST_BASE;
const dist = process.env.VK_TEST_DIST;
if (
  !output ||
  (!base && !dist) ||
  !process.env.PLAYWRIGHT_MODULE ||
  !process.env.CHROMIUM_PATH
)
  throw new Error(
    'Set VK_TEST_OUTPUT on mounted SSD, PLAYWRIGHT_MODULE, CHROMIUM_PATH, and VK_TEST_BASE (preview) or VK_TEST_DIST (immutable build)'
  );
const origin = base ?? 'https://fixture.invalid';
const wid = '00000000-0000-4000-8000-000000000010',
  sid = '00000000-0000-4000-8000-000000000020';
const ws = {
  id: wid,
  name: 'Isolated Send test',
  branch: 'fixture',
  task_id: null,
  container_ref: null,
  setup_completed_at: null,
  created_at: '2026-10-09T00:00:00Z',
  updated_at: '2026-10-09T00:00:00Z',
  archived: false,
  pinned: false,
  worktree_deleted: false,
  is_running: false,
};
const session = {
  id: sid,
  workspace_id: wid,
  name: 'Fixture session',
  executor: 'CODEX',
  agent_working_dir: null,
  created_at: ws.created_at,
  updated_at: ws.updated_at,
};
const info = {
  version: '0.1.42',
  machine_id: 'isolated',
  login_status: { status: 'logged_out' },
  remote_auth_degraded: null,
  environment: {
    os_type: 'linux',
    os_version: 'test',
    os_architecture: 'x86_64',
    bitness: '64',
  },
  capabilities: { CODEX: [] },
  shared_api_base: null,
  preview_proxy_port: null,
  executors: { CODEX: { DEFAULT: { CODEX: {} } } },
  config: {
    config_version: 'v8',
    theme: 'LIGHT',
    executor_profile: { executor: 'CODEX', variant: 'DEFAULT' },
    disclaimer_acknowledged: true,
    onboarding_acknowledged: true,
    remote_onboarding_acknowledged: true,
    notifications: {
      sound_enabled: false,
      push_enabled: false,
      sound_file: 'ABSTRACT_SOUND1',
    },
    editor: { editor_type: 'VS_CODE' },
    github: {},
    analytics_enabled: false,
    workspace_dir: null,
    last_app_version: '0.1.42',
    show_release_notes: false,
    language: 'EN',
    git_branch_prefix: 'vk',
    showcases: { seen_features: ['workspaces-guide'] },
    send_message_shortcut: 'ModifierEnter',
    relay_enabled: false,
  },
};
async function checkDraftLayout(page, editor, width) {
  const desktop = width >= 768;
  if (desktop) await page.setViewportSize({ width: 1920, height: 844 });

  const composer = page.locator('[data-chatbox-container="true"]');
  const transcript = page.locator('main .overflow-y-auto.scrollbar-none');
  const preview = page.getByRole('complementary', { name: 'Draft preview' });
  const send = page.getByRole('button', { name: 'Send', exact: true });
  await page
    .getByText('Fixture report paragraph 24', { exact: true })
    .waitFor();
  const isAtBottom = (el) =>
    el.scrollHeight > el.clientHeight &&
    Math.abs(el.scrollHeight - el.clientHeight - el.scrollTop) <= 1;
  await page.waitForFunction(isAtBottom, await transcript.elementHandle());

  async function checkCenteredComposer() {
    const area = await composer.boundingBox();
    const input = await editor.boundingBox();
    const chat = await transcript.boundingBox();
    assert.ok(
      Math.abs(input.x + input.width / 2 - area.x - area.width / 2) <= 2
    );
    assert.ok(input.y >= chat.y + chat.height - 1);
  }

  async function checkFullHeightSidebar() {
    const sidebar = await preview.boundingBox();
    const chat = await page.locator('.workspace-chat-transcript').boundingBox();
    const reply = await composer.boundingBox();
    assert.ok(
      sidebar.x >= Math.max(chat.x + chat.width, reply.x + reply.width) - 1
    );
    assert.ok(Math.abs(sidebar.y - chat.y) <= 1);
    assert.ok(
      Math.abs(sidebar.y + sidebar.height - reply.y - reply.height) <= 1
    );
  }

  const editorSize = () =>
    editor.evaluate((el) => ({
      height: el.clientHeight,
      scrollHeight: el.scrollHeight,
      lineHeight: parseFloat(getComputedStyle(el).lineHeight),
    }));
  const typeLine = async (line) => {
    await editor.press('Enter');
    await page.keyboard.insertText(`Draft line ${line}`);
  };

  await checkCenteredComposer();
  await editor.fill('Draft line 1');
  for (let line = 2; line <= 4; line++) await typeLine(line);
  const fourLines = await editorSize();
  assert.equal(fourLines.height, fourLines.scrollHeight);
  assert.ok(Math.abs(fourLines.height - 4 * fourLines.lineHeight) <= 1);
  assert.equal(await preview.count(), 0);
  await page.waitForFunction(isAtBottom, await transcript.elementHandle());
  const fourLineChatHeight = (await transcript.boundingBox()).height;

  await typeLine(5);
  if (desktop) await preview.waitFor();
  for (let line = 6; line <= 24; line++) await typeLine(line);
  const longDraft = await editorSize();
  assert.equal(longDraft.height, fourLines.height);
  assert.ok(longDraft.scrollHeight > longDraft.height);
  assert.equal((await transcript.boundingBox()).height, fourLineChatHeight);
  await checkCenteredComposer();
  await send.scrollIntoViewIfNeeded();
  const sendBox = await send.boundingBox();
  assert.ok(sendBox.y >= 0 && sendBox.y + sendBox.height <= 844);

  if (desktop) {
    await preview.getByText(/Draft line 24/).waitFor();
    assert.match(
      await preview.innerText(),
      /Draft line 1\b[\s\S]*Draft line 24/
    );
    assert.equal(await preview.locator('[contenteditable="true"]').count(), 0);
    await checkFullHeightSidebar();

    const draft = await editor.innerText();
    await editor.focus();
    await page.setViewportSize({ width: 1100, height: 844 });
    await checkCenteredComposer();
    await checkFullHeightSidebar();
    assert.equal(await editor.innerText(), draft);
    assert.ok(await editor.evaluate((el) => document.activeElement === el));
    await page.setViewportSize({ width: 1920, height: 844 });
    await checkCenteredComposer();
    assert.equal(await editor.innerText(), draft);
  } else {
    assert.equal(await preview.count(), 0);
    const scrollTop = await editor.evaluate((el) => {
      el.scrollTop = el.scrollHeight;
      return el.scrollTop;
    });
    assert.ok(scrollTop > 0, 'Long mobile drafts scroll internally');
  }

  await editor.fill('A shorter draft');
  await preview.waitFor({ state: 'detached' });
  await editor.fill('Draft text with wrapping. '.repeat(80));
  assert.equal((await editorSize()).height, fourLines.height);
  if (desktop) await preview.getByText(/Draft text with wrapping/).waitFor();
  else assert.equal(await preview.count(), 0);

  await transcript.hover();
  await page.mouse.wheel(0, -300);
  const jump = page.getByRole('button', {
    name: 'Scroll to bottom',
    exact: true,
  });
  await jump.waitFor();
  await editor.fill('A shorter draft');
  await preview.waitFor({ state: 'detached' });
  await jump.waitFor();
  await jump.click();
  await page.waitForFunction(isAtBottom, await transcript.elementHandle());
  if (desktop) await page.setViewportSize({ width, height: 844 });
  console.log('PASS draft layout', desktop ? '1920 → 1100 → 1920' : width);
}

const { chromium: testChromium } = await import(process.env.PLAYWRIGHT_MODULE);
const browser = await testChromium.launch({
  executablePath: process.env.CHROMIUM_PATH,
});
const results = [];
try {
  for (const width of JSON.parse(
    process.env.VK_TEST_WIDTHS ??
      (process.env.VK_EXPECT_BUG === '1' ? '[390,412]' : '[390,412,1440]')
  )) {
    for (const mode of JSON.parse(
      process.env.VK_TEST_MODES ?? '["existing","new","running"]'
    )) {
      console.log('START', width, mode);
      const mobile = width < 768;
      const context = await browser.newContext({
        viewport: { width, height: 844 },
        isMobile: mobile,
        hasTouch: mobile,
        ...(mobile && {
          userAgent:
            'Mozilla/5.0 (Linux; Android 15; SM-S936W) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36',
        }),
      });
      const writes = [],
        unknown = new Set();
      let failNext = false;
      let created = false;
      let queueNext = false;
      let queueStatus = { status: 'empty' };
      let releaseFirstSubmission;
      const firstSubmissionGate = new Promise((resolve) => {
        releaseFirstSubmission = resolve;
      });
      // Persist fixture drafts across page lifetimes, just like the server.
      const scratches = new Map();
      const scratchStreams = new Map();
      const draftPath = `/api/scratch/DRAFT_FOLLOW_UP/${sid}`;
      const publishScratch = (path) => {
        for (const stream of scratchStreams.get(path) ?? [])
          stream.send(
            JSON.stringify({
              JsonPatch: [
                {
                  op: 'replace',
                  path: '/scratch',
                  value: scratches.get(path) ?? null,
                },
              ],
            })
          );
      };
      const proc = {
        id: '00000000-0000-4000-8000-000000000030',
        session_id: sid,
        run_reason: 'codingagent',
        status: 'running',
        dropped: false,
        created_at: ws.created_at,
        updated_at: ws.updated_at,
        started_at: ws.created_at,
        completed_at: null,
        exit_code: null,
        executor_action: {
          typ: {
            type: 'CodingAgentInitialRequest',
            prompt: 'Fixture agent message',
            executor_config: { executor: 'CODEX', variant: null },
          },
          next_action: null,
        },
      };
      const sessionProcess =
        mode === 'new' ||
        (mode === 'existing' && process.env.VK_EXPECT_BUG === '1')
          ? null
          : mode === 'running'
            ? proc
            : { ...proc, status: 'completed', completed_at: ws.created_at };
      const submissions = () =>
        writes.filter(
          (w) =>
            w.path.endsWith('/follow-up') ||
            (w.path.endsWith('/queue') && w.method === 'POST')
        );
      const waitSubmissions = async (count) => {
        for (let i = 0; i < 200 && submissions().length < count; i++)
          await new Promise((resolve) => setTimeout(resolve, 25));
        assert.equal(
          submissions().length,
          count,
          'Expected fixture submission count'
        );
      };
      await context.route('**/*', async (route) => {
        const r = route.request(),
          u = new URL(r.url()),
          p = u.pathname;
        if (p.startsWith('/api/') || p.startsWith('/v1/')) {
          let data = [];
          if (!['GET', 'HEAD'].includes(r.method()))
            writes.push({
              path: p,
              method: r.method(),
              payload: r.postDataJSON(),
            });
          if (
            p.endsWith('/follow-up') ||
            (p.endsWith('/queue') && r.method() === 'POST')
          ) {
            await new Promise((resolve) => setTimeout(resolve, 300));
            if (submissions().length === 1 && process.env.VK_EXPECT_BUG !== '1')
              await firstSubmissionGate;
            if (failNext) {
              failNext = false;
              return route.fulfill({
                status: 500,
                json: {
                  success: false,
                  message: 'Fixture failure',
                  data: null,
                },
              });
            }
          }
          if (p.includes('/scratch/') && r.method() === 'DELETE')
            await new Promise((resolve) => setTimeout(resolve, 200));
          if (p === '/api/info') data = info;
          else if (p === '/api/config') data = info.config;
          else if (p === '/api/projects') data = [];
          else if (p === '/api/workspaces/summaries')
            data = {
              summaries: [
                {
                  workspace_id: wid,
                  latest_session_id: sid,
                  latest_process_status:
                    mode === 'running' ? 'running' : 'completed',
                  has_unseen_turns: false,
                },
              ],
            };
          else if (p === '/api/workspaces') data = [ws];
          else if (p === `/api/workspaces/${wid}`) data = ws;
          else if (p === '/api/sessions') {
            if (r.method() === 'POST') {
              created = true;
              data = session;
            } else data = mode === 'new' && !created ? [] : [session];
          } else if (p === `/api/sessions/${sid}`) data = session;
          else if (p.endsWith('/queue')) {
            if (r.method() === 'POST' && queueNext) {
              queueNext = false;
              const message = r.postDataJSON();
              queueStatus = {
                status: 'queued',
                message: {
                  session_id: sid,
                  data: message,
                  messages: [message],
                  queued_at: ws.created_at,
                  wait_for_capacity: false,
                },
              };
            }
            if (r.method() === 'DELETE') queueStatus = { status: 'empty' };
            data = queueStatus;
          } else if (p.includes('/scratch/')) {
            if (r.method() === 'PUT')
              scratches.set(p, {
                id: p.split('/').at(-1),
                ...r.postDataJSON(),
              });
            if (r.method() === 'DELETE') scratches.delete(p);
            publishScratch(p);
            data = scratches.get(p) ?? null;
          } else if (p === `/api/execution-processes/${proc.id}`)
            data = sessionProcess;
          else if (p === `/api/execution-processes/${proc.id}/log-history`)
            data = {
              entries: [
                {
                  index: 0,
                  entry: {
                    type: 'NORMALIZED_ENTRY',
                    content: {
                      timestamp: ws.created_at,
                      entry_type: { type: 'assistant_message' },
                      content: Array.from(
                        { length: 24 },
                        (_, index) => `Fixture report paragraph ${index + 1}`
                      ).join('\n\n'),
                    },
                  },
                },
              ],
              next_before: null,
            };
          else if (p.includes('subagent')) data = [];
          else if (p.includes('preset-options'))
            data = {
              models: [],
              agents: [],
              reasoning_options: [],
              permission_policies: [],
            };
          else unknown.add(p);
          return route.fulfill({
            json: { success: true, data, error_data: null, message: null },
          });
        }
        if (base && u.origin === new URL(base).origin) return route.continue();
        if (p.startsWith('/assets/') || p.endsWith('.webmanifest')) {
          const contentType = p.endsWith('.js')
            ? 'text/javascript'
            : p.endsWith('.css')
              ? 'text/css'
              : 'application/json';
          try {
            return route.fulfill({
              body: await fs.readFile(dist + p),
              contentType,
            });
          } catch {
            return route.fulfill({ status: 404 });
          }
        }
        if (r.resourceType() === 'document')
          return route.fulfill({
            body: await fs.readFile(dist + '/index.html'),
            contentType: 'text/html',
          });
        return route.fulfill({ status: 404 });
      });
      await context.routeWebSocket('**/*', (route) => {
        const u = new URL(route.url());
        if (process.env.VK_DEBUG) console.log('WS', u.pathname);
        let data = {};
        if (u.pathname.includes('workspaces/streams'))
          data = {
            workspaces:
              u.searchParams.get('archived') === 'true' ? {} : { [wid]: ws },
          };
        else if (u.pathname.includes('execution-processes/stream/session'))
          data = {
            execution_processes: sessionProcess
              ? { [sessionProcess.id]: sessionProcess }
              : {},
          };
        else if (u.pathname.includes('approvals')) data = { approvals: {} };
        else if (u.pathname.includes('/scratch/')) {
          const path = u.pathname.replace('/stream/ws', '');
          const streams = scratchStreams.get(path) ?? new Set();
          streams.add(route);
          scratchStreams.set(path, streams);
          route.onClose(() => streams.delete(route));
          data = { scratch: scratches.get(path) ?? null };
        }
        route.send(
          JSON.stringify({
            JsonPatch: Object.entries(data).map(([key, value]) => ({
              op: 'replace',
              path: `/${key}`,
              value,
            })),
          })
        );
        route.send(JSON.stringify({ Ready: true }));
      });
      const page = await context.newPage();
      const errors = [];
      page.on('pageerror', (e) => errors.push(e.message));
      const goto = (path) =>
        page.goto(origin + path, {
          waitUntil: 'domcontentloaded',
          timeout: 90000,
        });
      await goto('/');

      await page.waitForURL('**/workspaces', { timeout: 90000 });
      assert.equal(
        await page.locator('[contenteditable="true"]').count(),
        0,
        'Work View remains the landing screen'
      );
      await page.reload({ waitUntil: 'domcontentloaded' });
      await page.waitForURL('**/workspaces');
      await goto(`/workspaces/${wid}`);
      const editor = page.getByRole('textbox', { name: 'Markdown editor' });
      await editor.waitFor({ timeout: 90000 });
      if (mode === 'running')
        await page
          .getByText('Fixture agent message', { exact: true })
          .waitFor();
      if (
        mode === 'existing' &&
        process.env.VK_EXPECT_BUG !== '1' &&
        (mobile || width >= 1440)
      ) {
        await checkDraftLayout(page, editor, width);
      }
      await editor.fill('One tap fixture');

      if (process.env.VK_DEBUG)
        console.log(await page.locator('body').innerText(), errors, [
          ...unknown,
        ]);
      const simulateKeyboard = async () => {
        if (!mobile) return;
        await page.evaluate(() => {
          Object.defineProperty(window.visualViewport, 'height', {
            configurable: true,
            value: 500,
          });
          window.visualViewport.dispatchEvent(new Event('resize'));
        });
      };
      await simulateKeyboard();
      const send = () =>
        page.getByRole('button', {
          name: mode === 'running' ? 'Send correction' : 'Send',
          exact: true,
        });
      await send().waitFor();
      const before = await send().boundingBox();
      await page.evaluate(() => {
        window.sendEvents = [];
        for (const name of [
          'pointerdown',
          'pointerup',
          'mousedown',
          'mouseup',
          'focusout',
          'click',
        ])
          document.addEventListener(
            name,
            (e) =>
              window.sendEvents.push({
                name,
                target: e.target.tagName,
                text: e.target.textContent?.slice(0, 30),
                keyboard:
                  document.querySelector('.mobile-app-shell')?.dataset
                    .keyboardOpen,
              }),
            true
          );
      });
      const tap = async () => {
        const b = await send().boundingBox();
        return mobile
          ? page.touchscreen.tap(b.x + b.width / 2, b.y + b.height / 2)
          : send().click();
      };
      await fs.mkdir(output, { recursive: true });
      await page.screenshot({ path: `${output}/${width}-${mode}-focused.png` });
      await tap();

      await page.waitForTimeout(80);
      if (process.env.VK_EXPECT_BUG === '1' && mobile) {
        assert.equal(
          submissions().length,
          0,
          'Original first tap must miss Send'
        );
        const after = await send().boundingBox();
        assert.ok(after.y < before.y - 40, 'Original navigation shifts Send');
        await tap();
        await waitSubmissions(1);
        assert.equal(submissions().length, 1, 'Original second tap submits');
        results.push({
          width,
          mode,
          reproduced: true,
          shift: before.y - after.y,
          events: await page.evaluate(() => window.sendEvents),
        });
        await context.close();
        continue;
      }
      await waitSubmissions(1);
      assert.equal(submissions().length, 1, 'First activation submits once');
      assert.equal(
        submissions()[0].payload.prompt ?? submissions()[0].payload.message,
        'One tap fixture'
      );
      const pending = page.getByRole('button', {
        name: mode === 'running' ? 'Loading' : 'Sending',
        exact: true,
      });
      await pending.waitFor();
      assert.equal(
        await pending.isDisabled(),
        true,
        'Pending Send cannot become Stop'
      );
      // A second tap at the original coordinate during the delayed request must do nothing.
      if (mobile)
        await page.touchscreen.tap(
          before.x + before.width / 2,
          before.y + before.height / 2
        );
      else await pending.evaluate((el) => el.click());
      releaseFirstSubmission();
      await page.waitForTimeout(650);
      assert.equal(
        submissions().length,
        1,
        'Repeated activation does not duplicate or stop'
      );
      assert.equal(writes.filter((w) => w.path.endsWith('/stop')).length, 0);
      assert.equal(
        writes.filter((w) => w.path === '/api/sessions' && w.method === 'POST')
          .length,
        mode === 'new' ? 1 : 0,
        'New session is created once'
      );
      await page.screenshot({
        path: `${output}/${width}-${mode}-response.png`,
      });

      await editor.waitFor();
      assert.equal(
        await editor.innerText(),
        '',
        'Successful submission clears fixture draft'
      );
      const returnToWorkspace = async () => {
        await goto('/workspaces');
        await page.waitForURL('**/workspaces');
        await goto(`/workspaces/${wid}`);
        await editor.waitFor();
        if (mode === 'running')
          await page
            .getByText('Fixture agent message', { exact: true })
            .waitFor();
      };
      if (mode === 'running') {
        await returnToWorkspace();
        assert.equal(
          await editor.innerText(),
          '',
          'Sent steering stays cleared after navigation'
        );
        assert.equal(
          scratches.has(draftPath),
          false,
          'Delivered steering deletes persisted draft'
        );
        await page.reload({ waitUntil: 'domcontentloaded' });
        await editor.waitFor();
        assert.equal(
          await editor.innerText(),
          '',
          'Sent steering stays cleared after reload'
        );
        assert.equal(
          submissions().length,
          1,
          'Navigation never resends steering'
        );
      }
      // Failed request retains the draft and releases the admission guard for retry.
      failNext = true;
      await editor.fill('Retry fixture');
      await simulateKeyboard();
      await tap();
      await page.getByText(/Fixture failure/).waitFor();

      assert.equal(await editor.innerText(), 'Retry fixture');
      if (mode === 'running') {
        assert.equal(
          scratches.get(draftPath)?.payload.data.message,
          'Retry fixture'
        );
        await returnToWorkspace();
        assert.equal(
          await editor.innerText(),
          'Retry fixture',
          'Failed steering is recoverable after navigation'
        );
      }
      await editor.focus();
      await simulateKeyboard();
      await tap();
      await page.waitForTimeout(650);
      assert.equal(
        submissions().length,
        3,
        'One failed send and one explicit retry'
      );
      // Dragging away cancels activation; retaining focus must never submit on down.
      await editor.fill('Cancelled fixture');
      await simulateKeyboard();
      const b = await send().boundingBox();
      await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2);
      await page.mouse.down();
      await page.mouse.move(5, 100);
      await page.mouse.up();
      assert.equal(
        submissions().length,
        3,
        'Cancelled pointer gesture does not send'
      );
      // Keyboard activation follows the same guarded handler.
      await send().focus();
      await page.keyboard.press('Enter');
      await waitSubmissions(4);
      assert.equal(
        submissions().length,
        4,
        'Enter on focused Send submits once'
      );
      await page.waitForTimeout(650);
      if (mode === 'running') {
        queueNext = true;
        await editor.fill('Queue fallback fixture');
        await simulateKeyboard();
        await tap();
        const cancelQueue = page.getByRole('button', {
          name: 'Cancel Queue',
          exact: true,
        });
        await cancelQueue.waitFor();
        await page.waitForTimeout(650);
        assert.equal(
          scratches.get(draftPath)?.payload.data.message,
          'Queue fallback fixture',
          'Queue fallback retains recovery draft until consumption'
        );
        await returnToWorkspace();
        await cancelQueue.waitFor();
        assert.equal(
          await editor.innerText(),
          'Queue fallback fixture',
          'Queued message comes from queue state after navigation'
        );
        await cancelQueue.click();
        await send().waitFor();
        assert.equal(
          await editor.innerText(),
          'Queue fallback fixture',
          'Explicit cancellation restores queued message for editing'
        );
        assert.equal(
          submissions().length,
          5,
          'Queue cancellation does not resend'
        );
        await editor.focus();
        await simulateKeyboard();
      }
      if (mobile) {
        assert.equal(
          await page
            .locator('.mobile-app-shell')
            .getAttribute('data-keyboard-open'),
          'true'
        );
        await page.evaluate(() => {
          Object.defineProperty(window.visualViewport, 'height', {
            configurable: true,
            value: window.innerHeight,
          });
          window.visualViewport.dispatchEvent(new Event('resize'));
        });
        await page
          .getByRole('navigation', { name: 'Primary navigation' })
          .waitFor();
        assert.equal(
          await page
            .locator('.mobile-app-shell')
            .getAttribute('data-keyboard-open'),
          'false'
        );
      }
      assert.deepEqual(errors, [], 'No uncaught browser errors');
      await page.screenshot({ path: `${output}/${width}-${mode}-after.png` });
      results.push({
        width,
        mode,
        oneTap: true,
        repeatedTap: true,
        retry: true,
        cancel: true,
        keyboard: true,
        landing: true,
        ...(mode === 'running' && {
          draftNavigation: true,
          failedDraftRecovery: true,
          queueRestore: true,
        }),
        events: await page.evaluate(() => window.sendEvents),
      });
      console.log(
        `PASS ${width}px ${mode}: first tap, pending/duplicate, retry, cancellation, keyboard, Work View`
      );
      await fs.writeFile(
        `${output}/results.json`,
        JSON.stringify(results, null, 2)
      );
      await context.close();
    }
  }
  await fs.writeFile(
    `${output}/results.json`,
    JSON.stringify(results, null, 2)
  );
} finally {
  await browser.close();
}
