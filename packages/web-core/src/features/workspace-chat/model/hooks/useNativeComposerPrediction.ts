import { useEffect, useMemo, useState } from 'react';

type Suggestion = { session: string; execution: string; text: string };

type Blocker =
  | 'running'
  | 'subagent'
  | 'approval'
  | 'queue'
  | 'busy'
  | 'stream'
  | 'loading'
  | 'draft'
  | 'review'
  | 'attachment'
  | 'component'
  | 'send_error';
type PreviewEvent =
  | `blocked_${Blocker}`
  | 'hidden'
  | 'request'
  | 'pending'
  | 'received'
  | 'empty'
  | 'invalid'
  | 'http_error'
  | 'offline'
  | 'timeout'
  | 'cancelled'
  | 'visible'
  | 'accepted_tab'
  | 'accepted_space'
  | 'dismissed'
  | 'unmounted';

// Short batches, scoped to this mounted reply. No persistent device identifier.
// A diagnostic failure must never affect editing or the prediction request.
function diagnostics(session: string, execution: string) {
  let view = '';
  let events: PreviewEvent[] = [];
  let timer: number | undefined;
  const flush = () => {
    window.clearTimeout(timer);
    timer = undefined;
    if (!events.length) return;
    const body = JSON.stringify({ session, execution, view, events });
    events = [];
    void fetch('/_vk/composer/events', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body,
      keepalive: true,
      cache: 'no-store',
      redirect: 'error',
    }).catch(() => {});
  };
  const record = (event: PreviewEvent) => {
    if (!view) view = crypto.randomUUID().slice(0, 8);
    if (events.at(-1) === event) return;
    events.push(event);
    if (events.length >= 8) flush();
    else timer ??= window.setTimeout(flush, 250);
  };
  return {
    record,
    flush,
    get view() {
      return view;
    },
  };
}

// The server owns the prediction for this reply. Opening another tab or
// clearing a draft reads it again, without asking Codex for another sample.
export function useNativeComposerPrediction(
  session: string | undefined,
  execution: string | undefined,
  blocked: Blocker | undefined,
  mobile: boolean
) {
  const [preview, setPreview] = useState<Suggestion>();
  const eligible = !blocked;
  const trace = useMemo(
    () => (session && execution ? diagnostics(session, execution) : undefined),
    [session, execution]
  );

  useEffect(() => {
    if (!trace || !blocked || blocked === 'running') return;
    // Ignore short loading transitions while all the streams settle.
    const timer = window.setTimeout(
      () => trace.record(`blocked_${blocked}`),
      750
    );
    return () => window.clearTimeout(timer);
  }, [blocked, trace]);

  useEffect(() => {
    if (!trace) return;
    window.addEventListener('pagehide', trace.flush);
    return () => {
      window.removeEventListener('pagehide', trace.flush);
      trace.flush();
    };
  }, [trace]);

  useEffect(() => {
    setPreview(undefined);
    if (!session || !execution || !eligible || !trace) return;

    // An HTTP lookup can be lost while a device sleeps. The saved result
    // outlives readers, so a foreground event can safely resume the lookup.
    let reader: AbortController | undefined;
    let timer: number | undefined;
    let delivered = false;
    let failures = 0;
    const pause = () => {
      window.clearTimeout(timer);
      timer = undefined;
      if (reader) trace.record('cancelled');
      reader?.abort();
      reader = undefined;
    };
    const schedule = (delay: number) => {
      timer = window.setTimeout(() => {
        timer = undefined;
        void read();
      }, delay);
    };
    const read = async () => {
      if (
        delivered ||
        reader ||
        timer !== undefined ||
        document.visibilityState !== 'visible'
      )
        return;
      trace.record('request');
      const request = new AbortController();
      reader = request;
      const timeout = window.setTimeout(() => request.abort(), 12000);
      try {
        const response = await fetch('/_vk/composer', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-VK-Composer-View': trace.view,
          },
          body: JSON.stringify({ session, execution }),
          cache: 'no-store',
          redirect: 'error',
          signal: request.signal,
        });
        if (reader !== request) return;
        if (response.status === 202) {
          trace.record('pending');
          schedule(1000);
          return;
        }
        if (response.status >= 500) {
          trace.record('http_error');
          if (failures < 2) schedule(750 * ++failures);
          return;
        }
        if (
          response.status !== 200 ||
          !response.headers.get('content-type')?.startsWith('application/json')
        ) {
          trace.record(response.status === 204 ? 'empty' : 'http_error');
          return;
        }
        const data = await response.json();
        if (
          reader === request &&
          !request.signal.aborted &&
          data.execution === execution &&
          typeof data.text === 'string' &&
          data.text.trim() &&
          data.text.length <= 1000
        ) {
          trace.record('received');
          delivered = true;
          setPreview({ session, execution, text: data.text.trim() });
        } else if (reader === request) trace.record('invalid');
      } catch {
        if (reader === request)
          trace.record(request.signal.aborted ? 'timeout' : 'offline');
        // Bound automatic retries. Another foreground event can recover
        // a longer outage. Never retry a deliberate empty response on a timer.
        if (reader === request && failures < 2) {
          failures++;
          schedule(750 * failures);
        }
      } finally {
        window.clearTimeout(timeout);
        if (reader === request) reader = undefined;
      }
    };
    const resume = () => {
      if (document.visibilityState !== 'visible') {
        if (!delivered) trace.record('hidden');
        pause();
        return;
      }
      void read();
    };
    document.addEventListener('visibilitychange', resume);
    window.addEventListener('focus', resume);
    window.addEventListener('online', resume);
    window.addEventListener('pageshow', resume);
    window.addEventListener('pagehide', pause);
    resume();
    return () => {
      document.removeEventListener('visibilitychange', resume);
      window.removeEventListener('focus', resume);
      window.removeEventListener('online', resume);
      window.removeEventListener('pageshow', resume);
      window.removeEventListener('pagehide', pause);
      if (delivered) trace.record('unmounted');
      pause();
      trace.flush();
    };
  }, [session, execution, eligible, trace]);

  if (
    !eligible ||
    !preview ||
    preview.session !== session ||
    preview.execution !== execution
  )
    return;
  return {
    text: preview.text,
    mobile,
    onVisible: () => trace?.record('visible'),
    onAccept: () => {
      trace?.record(mobile ? 'accepted_space' : 'accepted_tab');
      setPreview(undefined);
    },
    onDismiss: () => {
      trace?.record('dismissed');
      setPreview(undefined);
    },
  };
}
