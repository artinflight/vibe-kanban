import type { ExecutionProcess, TokenUsageInfo } from 'shared/types';
import type { PatchTypeWithKey } from '@/shared/hooks/useConversationHistory/types';

// Prefer short, concrete offers. Reject compound actions, common permission
// requests and markup. Suggestions are untrusted text and always need review.
const offer =
  /^(?:(?:if you(?:'d like| want),? )?I can(?: also| now)? |(?:would you like me to|should I|do you want me to) |(?:the )?next (?:step|action) is to |I recommend (?:that we |you ))(.+?)[.?!]?$/i;
const action =
  /^(add|check|compare|cover|debug|document|explain|fix|implement|investigate|outline|review|show|summarize|test|trace|validate|verify|write) (.+)$/i;
const unsafe =
  /\b(and|or|then|before|after|unless|if|without|approve|approval|authorize|access|grant|permission|permissions|credentials?|passwords?|secrets?|tokens?|keys?|ignore|bypass|skip|delete|remove|drop|reset|deploy|publish|push|merge|production|install|restart|send|pay|purchase|your|my|me)\b/i;

function followUpForAction(value: string): string | null {
  const match = action.exec(value);
  if (!match || value.length > 112 || unsafe.test(value)) return null;
  const [, verb, subject] = match;
  if (
    !/^[a-z0-9][a-z0-9 -]+$/i.test(subject) ||
    /^(this|that|it|more|them)$/i.test(subject)
  )
    return null;
  return `Please ${verb.toLowerCase()} ${subject}.`;
}

/** A bounded, offline predictor. Silence is preferable to a generic reply. */
export function predictFollowUp(reply: string): string | null {
  if (!reply || reply.length > 16000 || /Human Needed::\s*Yes/i.test(reply))
    return null;
  const prose = reply
    .replace(/(?:```|~~~)[\s\S]*?(?:```|~~~|$)/g, '')
    .split(/\r?\n/)
    .filter((line) => !/^(?:\s*>| {4}|\t|\s*[^:]{1,20}::)/.test(line))
    .map((line) =>
      line
        .trim()
        .replace(/^#{1,6}\s+/, '')
        .replaceAll('**', '')
    )
    .filter(Boolean);
  const last = prose.at(-1);
  if (!last) return null;
  const sentence = last.split(/(?<=[.?!])\s+/).at(-1) ?? last;
  const offered = offer.exec(sentence);
  if (offered) return followUpForAction(offered[1]);

  const heading =
    /^(?:what['’]s next|next steps?|recommended next step)\s*[:-]?\s*/i;
  if (heading.test(last) || prose.at(-2)?.replace(heading, '') === '') {
    const next = last
      .replace(heading, '')
      .replace(/^(?:[-*]|1\.)\s+/, '')
      .replace(/\.$/, '');
    return followUpForAction(next);
  }
  if (sentence.endsWith('?')) {
    return /\b(?:which|prefer|choose|would you like)\b.*\b(?:or|options?)\b/i.test(
      sentence
    )
      ? 'Which option do you recommend, and what are the trade-offs?'
      : null;
  }

  // Use the latest validation outcome, including when a failure was fixed.
  const summary = prose.slice(-6).join(' ');
  const outcomes = summary.split(/(?<=[.?!])\s+/);
  const validation =
    outcomes.findLast((part) => /\b(?:tests?|specs?)\b/i.test(part)) ?? '';
  if (
    /\b(?:passed|passing|resolved|fixed|now pass|all green|(?:no|zero|0) (?:tests?|specs?))\b/i.test(
      validation
    )
  )
    return null;
  const failure =
    /^(?:the )?([a-z0-9-]{2,28}) (tests|specs) (?:still )?(?:failed|are failing)\b/i.exec(
      validation
    );
  if (
    failure &&
    !unsafe.test(failure[1]) &&
    !/^([0-9]+|all|some|these|several|many|two|three|four|five|the)$/i.test(
      failure[1]
    )
  ) {
    return `Please investigate why the ${failure[1]} ${failure[2]} failed.`;
  }
  if (
    /\b(?:tests?|specs?) (?:still )?(?:failed|failing|are failing)\b/i.test(
      validation
    )
  ) {
    return 'Please investigate the failing tests and explain the root cause.';
  }
  if (
    /\b(?:tests? (?:were )?not run|(?:did not|didn’t|didn't|could not|couldn't) run (?:the )?tests)\b/i.test(
      validation
    )
  ) {
    return 'Which tests would best verify these changes?';
  }
  return null;
}

export function completedReply(
  sessionId: string,
  processes: readonly ExecutionProcess[],
  entries: readonly PatchTypeWithKey[]
) {
  const process = processes.findLast(
    (p) =>
      !p.dropped && p.run_reason === 'codingagent' && p.session_id === sessionId
  );
  if (process?.status !== 'completed') return null;
  // The conversation reducer only emits this marker for a settled timeline.
  const end = entries.at(-1);
  if (end?.type !== 'NORMALIZED_ENTRY') return null;
  const marker = end.content.entry_type;
  if (marker.type !== 'next_action' || marker.failed || marker.needs_setup)
    return null;

  // Ignore trailing accounting messages, never search older conversation turns.
  for (let i = entries.length - 2; i >= Math.max(0, entries.length - 10); i--) {
    const entry = entries[i];
    if (
      entry.executionProcessId !== process.id ||
      entry.type !== 'NORMALIZED_ENTRY'
    )
      return null;
    const kind = entry.content.entry_type.type;
    if (kind === 'token_usage_info' || kind === 'system_message') continue;
    if (kind !== 'assistant_message') return null;
    return { key: entry.patchKey, text: entry.content.content };
  }
  return null;
}

// A cache hit still counts toward the reported context size. Reserve room
// for the sampling prompt and short response inside the actual model window.
export function hasPredictionRoom(usage: TokenUsageInfo | null) {
  return (
    !!usage &&
    usage.total_tokens > 0 &&
    usage.total_tokens + 1024 <= usage.model_context_window
  );
}
