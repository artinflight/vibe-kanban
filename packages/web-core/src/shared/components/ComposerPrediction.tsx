import { useLayoutEffect, useRef } from 'react';
import { useLexicalComposerContext } from '@lexical/react/LexicalComposerContext';
import { $getRoot, $getSelection, $isRangeSelection } from 'lexical';

export interface ComposerPredictionProps {
  text: string;
  mobile: boolean;
  onDismiss: () => void;
  onAccept: () => void;
  onVisible: () => void;
}

// Mount through RichTextPlugin's placeholder slot so a hidden suggestion can
// never own a shortcut. Native beforeinput covers software keyboards that only
// emit an unidentified keydown. Keep the same focused contenteditable throughout.
export function ComposerPrediction({
  text,
  mobile,
  onDismiss,
  onAccept,
  onVisible,
}: ComposerPredictionProps) {
  const [editor] = useLexicalComposerContext();
  const element = useRef<HTMLDivElement>(null);
  const reported = useRef(false);

  // The placeholder can be mounted in a hidden pane or a background tab.
  // Record visibility only after it intersects the viewport in a visible tab.
  useLayoutEffect(() => {
    const node = element.current;
    if (
      reported.current ||
      !node ||
      typeof IntersectionObserver === 'undefined'
    )
      return;
    let intersecting = false;
    const observe = () => {
      if (!intersecting || document.visibilityState !== 'visible') return;
      if (
        node.checkVisibility &&
        !node.checkVisibility({
          checkOpacity: true,
          checkVisibilityCSS: true,
        })
      )
        return;
      if (reported.current) return;
      reported.current = true;
      onVisible();
      observer.disconnect();
      document.removeEventListener('visibilitychange', observe);
    };
    const observer = new IntersectionObserver(([entry]) => {
      intersecting = entry.intersectionRatio > 0;
      observe();
    });
    observer.observe(node);
    document.addEventListener('visibilitychange', observe);
    return () => {
      observer.disconnect();
      document.removeEventListener('visibilitychange', observe);
    };
  }, [onVisible]);

  useLayoutEffect(() => {
    const root = editor.getRootElement();
    if (!root) return;
    function accept(event: KeyboardEvent | InputEvent) {
      if (
        event.defaultPrevented ||
        !event.cancelable ||
        event.isComposing ||
        editor.isComposing() ||
        !editor.isEditable() ||
        root !== document.activeElement ||
        root?.textContent ||
        root?.hasAttribute('aria-activedescendant')
      )
        return;

      editor.update(
        () => {
          const selection = $getSelection();
          if (
            !$isRangeSelection(selection) ||
            !selection.isCollapsed() ||
            $getRoot().getTextContentSize() !== 0
          )
            return;
          event.preventDefault();
          event.stopImmediatePropagation();
          selection.insertText(text);
          onAccept();
        },
        { discrete: true }
      );
    }

    function keydown(event: KeyboardEvent) {
      if (
        event.ctrlKey ||
        event.metaKey ||
        event.altKey ||
        event.shiftKey ||
        event.repeat
      )
        return;
      if (event.key === (mobile ? ' ' : 'Tab')) accept(event);
    }
    function beforeInput(event: InputEvent) {
      if (
        mobile &&
        event.inputType === 'insertText' &&
        event.data === ' ' &&
        !event.isComposing
      ) {
        accept(event);
      }
      if (!event.defaultPrevented) onDismiss();
    }

    root.addEventListener('keydown', keydown, true);
    root.addEventListener('beforeinput', beforeInput, true);
    root.addEventListener('compositionstart', onDismiss, true);
    return () => {
      root.removeEventListener('keydown', keydown, true);
      root.removeEventListener('beforeinput', beforeInput, true);
      root.removeEventListener('compositionstart', onDismiss, true);
    };
  }, [editor, mobile, onAccept, onDismiss, text]);

  return (
    <div
      ref={element}
      className="composer-prediction col-start-1 row-start-1 min-w-0 whitespace-pre-wrap break-words text-low pointer-events-none select-none"
      aria-hidden="true"
    >
      {text}
    </div>
  );
}
