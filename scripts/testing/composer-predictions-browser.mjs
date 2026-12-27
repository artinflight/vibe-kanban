// In-memory Chromium fixture. Exercises the real editor without a backend or agent.
import assert from "node:assert/strict";
import { resolve } from "node:path";
import { readFileSync } from "node:fs";
import { build } from "esbuild";
const { chromium } = await import(
  process.env.PLAYWRIGHT_MODULE ?? "playwright"
);
// Optional sanitized result from the bounded Codex probe. Never launch a provider here.
const measurement = process.env.VK_COMPOSER_MEASUREMENT;
const text = measurement
  ? JSON.parse(readFileSync(measurement, "utf8")).prediction
  : "Please add regression tests for the empty follow-up queue on mobile devices.";
assert.ok(
  typeof text === "string" && text.trim(),
  "A nonempty sample is required",
);
const bundle = await build({
  stdin: {
    resolveDir: resolve("packages/web-core/src"),
    loader: "tsx",
    contents: `
      import { useState } from 'react';
      import { useNativeComposerPrediction } from './features/workspace-chat/model/hooks/useNativeComposerPrediction';
      import { createRoot } from 'react-dom/client';
      import Editor from './shared/components/WYSIWYGEditor';
      import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
      import { useSessionQueueInteraction } from './features/workspace-chat/model/hooks/useSessionQueueInteraction';
      import { useUiPreferencesScratch } from './shared/hooks/useUiPreferencesScratch';
      import { useComposerPredictionPreference } from './shared/hooks/useUiPreferencesScratch';
      const client = new QueryClient();
      const params = window.testParams;
      function Harness() {
        const [draft, setDraft] = useState(params.draft);
        const [visible, show] = useState(params.visible);
        useUiPreferencesScratch();
        const pref = useComposerPredictionPreference();
        const queue = useSessionQueueInteraction({sessionId:'active'});
        const [running, setRunning] = useState(!params.completedAt);
        window.complete = () => setRunning(false);
        window.setEnabled = pref.setEnabled;
        window.show = show;
        window.ready = pref.ready && queue.isQueueConfirmedEmpty;
        const native = useNativeComposerPrediction('session', params.native && pref.enabled ? 'process' : undefined, running,
          !running && visible && window.ready && !draft && pref.enabled, params.mobile, params.completedAt);
        return <Editor value={draft} placeholder="Ordinary placeholder"
          prediction={params.native ? native : visible && window.ready && pref.enabled ? {text:params.text,mobile:params.mobile,onDismiss:()=>show(false)} : undefined}
          onChange={value=>{ window.writes.push(value); setDraft(value) }}
          onCmdEnter={()=>window.sends++} />;
      }
      createRoot(document.getElementById('app')).render(<QueryClientProvider client={client}><Harness/></QueryClientProvider>);
    `,
  },
  define: { "process.env.NODE_ENV": '"production"' },
  write: false,
  bundle: true,
  jsx: "automatic",
  tsconfig: "packages/web-core/tsconfig.json",
  plugins: [
    {
      name: "offline-services",
      setup(builder) {
        builder.onResolve({ filter: /^@\// }, (args) => {
          if (/(useUiPreferencesStore|useDebouncedCallback)$/.test(args.path))
            return;
          return { path: args.path, namespace: "offline" };
        });
        builder.onLoad({ filter: /.*/, namespace: "offline" }, () => ({
          resolveDir: resolve("packages/web-core/src"),
          contents: `
      import {useUiPreferencesStore} from '@/shared/stores/useUiPreferencesStore';
      export {useUiPreferencesStore};
      export class ApiError extends Error {}
      export const useAppRuntime=()=>'remote', savedChatMessagesApi={}, durableUiPreferencesApi={};
      export const queueApi = {getStatus:async()=>window.testParams.queue};
      import {useState} from 'react';
      export function useScratch(_type,id) {
        const dedicated = id==='00000000-0000-0000-0000-0000000000c9';
        const [scratch, setScratch]=useState(dedicated ? window.testParams.scratch : null);
        return {isLoading:false,isConnected:true,scratch,updateScratch:async update=>{
          if(dedicated){window.saved={...update,id};setScratch(window.saved)}
        }};
      }
      export const useDiffPaths=()=>[], useHostId=()=>null,
        useSlashCommands=()=>({commands:[]}), cn=(...args)=>args.filter(Boolean).join(' '),
        repoApi={}, searchTagsAndFiles=()=>[], TagEditDialog={}, ImagePreviewDialog={},
        SelectionDialog={}, buildRepoSelectionPages=()=>[], fetchAttachmentSasUrl=()=>{},
        writeClipboardViaBridge=()=>{}, ReadOnlyCodeBlockCopyPlugin=()=>null,
        findSummaryMetadataChildren=()=>[];
    `,
        }));
      },
    },
  ],
});
const browser = await chromium.launch({
  executablePath: process.env.CHROMIUM_PATH,
});
try {
  for (const mobile of [false, true]) {
    const page = await browser.newPage({
      isMobile: mobile,
      hasTouch: mobile,
      viewport: { width: mobile ? 360 : 1024, height: 740 },
    });
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("console", (message) => {
      if (message.type() === "error") errors.push(message.text());
    });
    const origin = "https://fixture.invalid/";
    await page.route("**/*", (route) => {
      if (route.request().url() === origin)
        return route.fulfill({
          contentType: "text/html",
          body: "<html></html>",
        });
      errors.push(route.request().url());
      return route.abort();
    });
    page.setDefaultTimeout(3500);
    const editor = page.locator("[contenteditable=true]");
    const ghost = page.locator(".composer-prediction");
    async function setup(
      draft = "",
      visible = true,
      queue = { status: "empty" },
      scratch = null,
      native = false,
      replyAge,
    ) {
      await page.goto(origin);
      if (replyAge !== undefined) await page.reload();
      await page.setContent(
        '<meta name="viewport" content="width=device-width"><style>.grid{display:grid}.col-start-1{grid-area:1/1}.pointer-events-none{pointer-events:none}p{margin:0}</style><div id="app"></div><button>Next</button>',
      );
      await page.evaluate(
        (params) =>
          Object.assign(window, {
            testParams: params,
            writes: [],
            sends: 0,
            calls: 0,
            fetch: async (url, options) => {
              if (url !== "/_vk/composer") return { ok: false };
              window.calls++;
              window.signal = options.signal;
              return new Promise(
                (resolve) =>
                  (window.respond = () =>
                    resolve(
                      Response.json({
                        execution: "process",
                        text: params.text,
                      }),
                    )),
              );
            },
          }) && null,
        {
          mobile,
          draft,
          text,
          visible,
          queue,
          scratch,
          native,
          completedAt:
            replyAge === undefined
              ? undefined
              : new Date(Date.now() - replyAge).toISOString(),
        },
      );
      await page.addScriptTag({ content: bundle.outputFiles[0].text });
      await editor.waitFor();
      await editor.click();
      if (queue.status === "empty")
        await page.waitForFunction(() => window.ready);
      if (!scratch && !native)
        await page.evaluate(() => window.setEnabled(true));
    }
    try {
      await setup();
      await ghost.waitFor();
      assert.equal(await ghost.textContent(), text);
      assert.equal(await editor.textContent(), "");
      assert.deepEqual(await page.evaluate(() => window.writes), []);
      const box = await editor.boundingBox(),
        preview = await ghost.boundingBox();
      assert.deepEqual(box, preview);
      if (mobile && text.length > 60) assert.ok(preview.height > 25);
      await page.keyboard.press(mobile ? "Space" : "Tab");
      await ghost.waitFor({ state: "detached" });
      assert.equal(await editor.textContent(), text);
      assert.deepEqual(await page.evaluate(() => window.writes), [text]);
      assert.equal(
        await editor.evaluate((el) => el === document.activeElement),
        true,
      );
      await page.keyboard.type("!");
      assert.equal(await editor.textContent(), text + "!");
      assert.equal(await page.evaluate(() => window.sends), 0);

      await setup();
      await page.keyboard.type("x");
      await page.keyboard.press("Backspace");
      await page.getByText("Ordinary placeholder").waitFor();
      assert.equal(await ghost.count(), 0);
      await page.keyboard.press(mobile ? "Space" : "Tab");
      if (mobile) assert.equal((await editor.textContent()).length, 1);
      else
        assert.equal(
          await page.evaluate(() => document.activeElement.tagName),
          "BUTTON",
        );

      await setup("Existing draft");
      assert.equal(await ghost.count(), 0);
      await page.keyboard.press(mobile ? "Space" : "Tab");
      assert.ok((await editor.textContent()).includes("Existing draft"));
      assert.equal(await page.evaluate(() => window.sends), 0);

      await setup();
      await page.evaluate(() => window.show(false));
      await ghost.waitFor({ state: "detached" });
      await page.keyboard.press(mobile ? "Space" : "Tab");
      assert.ok(!(await editor.textContent()).includes(text));

      if (mobile) {
        await setup();
        const canceled = await editor.evaluate(
          (el) =>
            !el.dispatchEvent(
              new InputEvent("beforeinput", {
                inputType: "insertText",
                data: " ",
                bubbles: true,
                cancelable: true,
              }),
            ),
        );
        assert.equal(canceled, true);
        assert.deepEqual(await page.evaluate(() => window.writes), [text]);
        assert.equal(await editor.textContent(), text);
        assert.equal(await page.evaluate(() => window.sends), 0);
      } else {
        await setup();
        await page.keyboard.press("Space");
        assert.equal((await editor.textContent()).length, 1);
        await setup();
        await page.keyboard.press("Shift+Tab");
        assert.deepEqual(await page.evaluate(() => window.writes), []);
      }
      await setup("", true, {
        status: "queued",
        message: {
          data: { message: "Queued draft", executor_config: {} },
          messages: [],
        },
      });
      assert.equal(await ghost.count(), 0);
      await setup("", true, {
        status: "restoring",
        revival: { state: "held" },
      });
      assert.equal(await ghost.count(), 0);
      await setup();
      await ghost.waitFor();
      await page.evaluate(() => window.setEnabled(false));
      await ghost.waitFor({ state: "detached" });
      await page.waitForFunction(
        () =>
          window.saved?.payload.data.expanded["native-composer-predictions"] ===
          false,
      );
      const saved = await page.evaluate(() => window.saved);
      await setup("", true, { status: "empty" }, saved);
      assert.equal(await ghost.count(), 0);
      await page.evaluate(() => window.setEnabled(true));
      await ghost.waitFor();
      // Native requests require opt-in AND a foreground completion.
      await setup("", true, undefined, null, true);
      await page.evaluate(() => window.complete());
      await page.waitForTimeout(420);
      assert.equal(await page.evaluate(() => window.calls), 0);
      await page.evaluate(() => window.setEnabled(true));
      await page.waitForTimeout(420);
      assert.equal(await page.evaluate(() => window.calls), 0);
      for (const interrupt of [true, false]) {
        await setup("", true, undefined, null, true);
        await page.evaluate(() => window.setEnabled(true));
        await page.waitForTimeout(40);
        await page.evaluate(() => window.complete());
        await page.waitForFunction(() => window.calls === 1);
        if (interrupt) {
          await page.keyboard.type("My own draft");
          await page.waitForFunction(() => window.signal.aborted);
        }
        await page.evaluate(() => window.respond());
        if (interrupt) {
          assert.equal(await editor.textContent(), "My own draft");
          assert.equal(await ghost.count(), 0);
        } else {
          await ghost.waitFor();
          await page.keyboard.press(mobile ? "Space" : "Tab");
          assert.equal(await editor.textContent(), text);
          assert.equal(await page.evaluate(() => window.sends), 0);
        }
      }
      for (const age of [1801000, 1020000, 5000]) {
        await setup("", true, undefined, null, true, age);
        await page.evaluate(() => window.setEnabled(true));
        if (age > 1800000) {
          await page.waitForTimeout(450);
          assert.equal(await page.evaluate(() => window.calls), 0);
          continue;
        }
        await page.waitForFunction(() => window.calls === 1);
        await page.evaluate(() => window.respond());
        await ghost.waitFor();
        await page.keyboard.type("x");
        await page.keyboard.press("Backspace");
        await page.waitForTimeout(450);
        assert.equal(await page.evaluate(() => window.calls), 1);
        assert.equal(await ghost.count(), 0);
      }
      assert.deepEqual(errors, []);
      console.log(mobile ? "Mobile emulation passed" : "Desktop passed");
    } finally {
      if (errors.length) console.error(errors.slice(0, 3));
      await page.close();
    }
  }
} finally {
  await browser.close();
}
