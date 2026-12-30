import { useEffect, useState, type ComponentPropsWithoutRef } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import WYSIWYGEditor from '@/shared/components/WYSIWYGEditor';
import { cn } from '@/shared/lib/utils';

type SessionReplyEditorProps = ComponentPropsWithoutRef<
  typeof WYSIWYGEditor
> & {
  previewTarget?: HTMLDivElement | null;
};

export function SessionReplyEditor({
  previewTarget,
  value,
  ...editorProps
}: SessionReplyEditorProps) {
  const { t } = useTranslation('tasks');
  const [editor, setEditor] = useState<HTMLDivElement | null>(null);
  const [isOverflowing, setIsOverflowing] = useState(false);

  useEffect(() => {
    if (!previewTarget || !editor) return;

    const measure = () =>
      setIsOverflowing(editor.scrollHeight > editor.clientHeight);

    // Wrapped lines can change without a text edit. Edits can also change
    // scrollHeight while the capped editor's visible size stays the same.
    const resizeObserver = new ResizeObserver(measure);
    const mutationObserver = new MutationObserver(measure);
    resizeObserver.observe(editor);
    mutationObserver.observe(editor, {
      childList: true,
      characterData: true,
      subtree: true,
    });
    editor.addEventListener('load', measure, true);
    measure();

    return () => {
      resizeObserver.disconnect();
      mutationObserver.disconnect();
      editor.removeEventListener('load', measure, true);
    };
  }, [editor, previewTarget]);

  const previewLabel = t('conversation.draftPreview', 'Draft preview');

  return (
    <>
      <WYSIWYGEditor
        {...editorProps}
        value={value}
        contentEditableRef={previewTarget ? setEditor : undefined}
        className={cn(
          'session-reply-editor min-h-double overflow-y-auto',
          previewTarget ? 'workspace-reply-editor' : 'max-h-[50vh]'
        )}
      />
      {previewTarget &&
        isOverflowing &&
        value.length > 0 &&
        createPortal(
          <aside
            aria-label={previewLabel}
            className="flex h-full min-h-0 min-w-0 flex-col border-l border-border bg-secondary"
          >
            <h2 className="shrink-0 border-b border-border px-base py-base text-base font-medium text-high">
              {previewLabel}
            </h2>
            <div
              tabIndex={0}
              className="min-h-0 flex-1 overflow-y-auto overscroll-contain whitespace-pre-wrap px-base py-base text-base text-normal [overflow-wrap:anywhere] focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-brand"
            >
              {value}
            </div>
          </aside>,
          previewTarget
        )}
    </>
  );
}
