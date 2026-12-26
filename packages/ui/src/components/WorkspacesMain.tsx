import type { ReactNode, RefCallback, RefObject } from 'react';
import { useTranslation } from 'react-i18next';
import { ArrowDownIcon, SpinnerIcon } from '@phosphor-icons/react';
import { cn } from '../lib/cn';

export interface WorkspacesMainWorkspace {
  id: string;
}

interface WorkspacesMainProps {
  workspaceWithSession: WorkspacesMainWorkspace | undefined;
  isLoading: boolean;
  showLoadingOverlay?: boolean;
  conversationRef: RefObject<HTMLDivElement>;
  conversationContent?: ReactNode;
  chatBoxContent: ReactNode;
  draftPreviewRef?: RefCallback<HTMLDivElement>;
  contextBarContent?: ReactNode;
  isAtBottom?: boolean;
  onScrollToBottom?: (behavior?: 'auto' | 'smooth') => void;
  isMobile?: boolean;
}

export function WorkspacesMain({
  workspaceWithSession,
  isLoading,
  showLoadingOverlay = false,
  conversationRef,
  conversationContent,
  chatBoxContent,
  draftPreviewRef,
  contextBarContent,
  isAtBottom = true,
  onScrollToBottom,
  isMobile,
}: WorkspacesMainProps) {
  const { t } = useTranslation(['tasks', 'common']);

  // Always render the main structure to prevent chat box flash during workspace transitions
  return (
    <main
      className={cn(
        '@container/workspace-chat flex min-w-0 flex-1 flex-col bg-primary',
        isMobile ? 'min-h-0' : 'h-full'
      )}
    >
      <div className="grid min-h-0 flex-1 grid-rows-[minmax(0,1fr)_auto]">
        <div className="workspace-chat-reading-area grid min-h-0 grid-rows-[minmax(0,1fr)]">
          <div
            ref={conversationRef}
            className="workspace-chat-transcript relative flex min-h-0 min-w-0 flex-col"
          >
            {isLoading ? (
              <div className="flex-1 flex items-center justify-center">
                <SpinnerIcon className="size-6 animate-spin text-low" />
              </div>
            ) : !workspaceWithSession ? (
              <div className="flex-1 flex items-center justify-center">
                <p className="text-low">
                  {t('common:workspaces.selectToStart')}
                </p>
              </div>
            ) : (
              <>
                {showLoadingOverlay && (
                  <div className="absolute inset-0 z-10 flex items-center justify-center bg-primary">
                    <SpinnerIcon className="size-6 animate-spin text-low" />
                  </div>
                )}
                {conversationContent}
              </>
            )}
            {workspaceWithSession && !isAtBottom && (
              <div className="flex justify-center pointer-events-none">
                <div className="w-chat max-w-full relative">
                  <button
                    type="button"
                    onClick={() => onScrollToBottom?.('auto')}
                    className="absolute bottom-2 right-4 z-10 pointer-events-auto flex items-center justify-center size-8 rounded-full bg-secondary/80 backdrop-blur-sm border border-secondary text-low hover:text-normal hover:bg-secondary shadow-md transition-all"
                    aria-label="Scroll to bottom"
                    title="Scroll to bottom"
                  >
                    <ArrowDownIcon className="size-icon-base" weight="bold" />
                  </button>
                </div>
              </div>
            )}
            {workspaceWithSession ? contextBarContent : null}
          </div>
          {draftPreviewRef && (
            <div
              ref={draftPreviewRef}
              className="workspace-draft-preview-host"
            />
          )}
        </div>
        <div
          className="flex justify-center @container pl-px"
          data-chatbox-container="true"
        >
          {chatBoxContent}
        </div>
      </div>
    </main>
  );
}
