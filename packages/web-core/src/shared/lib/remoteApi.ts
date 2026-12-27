import type {
  AttachmentUrlResponse,
  AttachmentWithBlob,
  CommitAttachmentsRequest,
  CommitAttachmentsResponse,
  ConfirmUploadRequest,
  InitUploadRequest,
  InitUploadResponse,
  ListRelayHostsResponse,
  RelayHost,
  UpdateIssueRequest,
  UpdateProjectRequest,
  UpdateProjectStatusRequest,
} from 'shared/remote-types';
import { getAuthRuntime } from '@/shared/lib/auth/runtime';
import { syncRelayApiBaseWithRemote } from '@/shared/lib/relayBackendApi';

const BUILD_TIME_API_BASE = import.meta.env.VITE_VK_SHARED_API_BASE || '';

// Mutable module-level variable — overridden at runtime by ConfigProvider
// when VK_SHARED_API_BASE is set (for self-hosting support)
let _remoteApiBase: string = BUILD_TIME_API_BASE;

/**
 * Set the remote API base URL at runtime.
 * Called by ConfigProvider when /api/info returns a shared_api_base value.
 * `undefined` preserves the build-time fallback; `null` clears it for local-only mode.
 */
export function setRemoteApiBase(base: string | null | undefined) {
  _remoteApiBase = base === undefined ? BUILD_TIME_API_BASE : (base ?? '');
  if (_remoteApiBase) {
    syncRelayApiBaseWithRemote(_remoteApiBase);
  }
}

/**
 * Get the current remote API base URL.
 * Returns the runtime value if set by ConfigProvider, otherwise the build-time default.
 */
export function getRemoteApiUrl(): string {
  return _remoteApiBase;
}

export function hasRemoteApiUrl(): boolean {
  return _remoteApiBase.trim().length > 0;
}

// Backward-compatible export — consumers should migrate to getRemoteApiUrl()
export const REMOTE_API_URL = BUILD_TIME_API_BASE;

export const makeRequest = async (
  path: string,
  options: RequestInit = {},
  retryOn401 = true
): Promise<Response> => {
  return makeAuthenticatedRequest(getRemoteApiUrl(), path, options, retryOn401);
};

async function makeAuthenticatedRequest(
  baseUrl: string,
  path: string,
  options: RequestInit = {},
  retryOn401 = true
): Promise<Response> {
  const authRuntime = getAuthRuntime();
  const token = await authRuntime.getToken();

  const headers = new Headers(options.headers ?? {});
  if (!headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  if (!token) {
    if (path.startsWith('/v1/')) {
      return fetch(path, {
        ...options,
        headers,
        credentials: 'include',
      });
    }
    throw new Error('Not authenticated');
  }

  headers.set('Authorization', `Bearer ${token}`);
  headers.set('X-Client-Version', __APP_VERSION__);
  headers.set('X-Client-Type', 'frontend');

  const response = await fetch(`${baseUrl}${path}`, {
    ...options,
    headers,
    credentials: 'include',
  });

  // Handle 401 - token may have expired
  if (response.status === 401 && retryOn401) {
    const newToken = await authRuntime.triggerRefresh();
    if (newToken) {
      // Retry the request with the new token
      headers.set('Authorization', `Bearer ${newToken}`);
      return fetch(`${baseUrl}${path}`, {
        ...options,
        headers,
        credentials: 'include',
      });
    }
    // Refresh failed, throw an auth error
    throw new Error('Session expired. Please log in again.');
  }

  return response;
}

export interface BulkUpdateIssueItem {
  id: string;
  changes: Partial<UpdateIssueRequest>;
}

export interface BulkUpdateProjectItem {
  id: string;
  changes: Partial<UpdateProjectRequest>;
}

// The local compatibility API already persists enabled issue flags. Store the
// parent and sibling order in one flag so the two fields round-trip together.
const LOCAL_ISSUE_PARENT = 'local_issue_parent/';
const ISSUE_ID_PATTERN = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
type IssueFields = Record<string, unknown>;

function issueMetadata(value: unknown): IssueFields {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as IssueFields)
    : {};
}

function readIssueParent(issue: IssueFields) {
  const flags = issueMetadata(issueMetadata(issue.extension_metadata).vk_flags);
  const flag = Object.keys(flags).find(
    (key) => key.startsWith(LOCAL_ISSUE_PARENT) && flags[key] === true
  );
  if (!flag) {
    return {
      flagged: false,
      parent:
        typeof issue.parent_issue_id === 'string'
          ? issue.parent_issue_id
          : null,
      order: issue.parent_issue_sort_order,
    };
  }
  const [parent, rawOrder] = flag.slice(LOCAL_ISSUE_PARENT.length).split('/');
  const order = rawOrder ? Number(rawOrder) : NaN;
  return {
    flagged: true,
    parent: ISSUE_ID_PATTERN.test(parent) ? parent : null,
    order: Number.isFinite(order) ? order : null,
  };
}

export function readLocalIssueHierarchy<T extends IssueFields>(rows: T[]): T[] {
  const byId = new Map(rows.map((row) => [row.id, row]));
  return rows.map((row) => {
    const link = readIssueParent(row);
    if (!link.flagged) return row;
    const visited = new Set([row.id]);
    let ancestor = link.parent;
    while (ancestor) {
      const parent = byId.get(ancestor);
      if (
        !parent ||
        parent.project_id !== row.project_id ||
        visited.has(ancestor)
      ) {
        return { ...row, parent_issue_id: null, parent_issue_sort_order: null };
      }
      visited.add(ancestor);
      ancestor = readIssueParent(parent).parent;
    }
    return {
      ...row,
      parent_issue_id: link.parent,
      parent_issue_sort_order: link.parent ? link.order : null,
    };
  });
}

export async function prepareLocalIssueWrites(
  projectId: string | undefined,
  writes: IssueFields[],
  create = false
): Promise<IssueFields[]> {
  const hasHierarchy = (changes: IssueFields) =>
    'parent_issue_id' in changes || 'parent_issue_sort_order' in changes;
  const needsSnapshot = (write: IssueFields) =>
    create
      ? write.parent_issue_id != null
      : hasHierarchy(write) || 'extension_metadata' in write;
  if (!projectId || hasRemoteApiUrl() || !writes.some(needsSnapshot))
    return writes;

  const result = await makeRequest(
    `/v1/fallback/issues?project_id=${encodeURIComponent(projectId)}`,
    { cache: 'no-store' }
  );
  if (!result.ok)
    throw new Error('Could not load current local issue hierarchy');
  const payload = (await result.json()) as { issues: IssueFields[] };
  const current = new Map(payload.issues.map((issue) => [issue.id, issue]));
  const pendingParents = new Map<unknown, string | null>();

  const updates = writes.map((write) => {
    if (!needsSnapshot(write)) return write;
    const { parent_issue_id, parent_issue_sort_order, ...rest } = write;
    const issue = current.get(write.id);
    if (!create && issue?.project_id !== projectId) {
      throw new Error('Issue is unavailable in this local project');
    }

    const storedMetadata = issueMetadata(issue?.extension_metadata);
    const metadata = {
      ...issueMetadata(
        'extension_metadata' in rest ? rest.extension_metadata : storedMetadata
      ),
    };
    const flags = { ...issueMetadata(metadata.vk_flags) };
    for (const flag of Object.keys(flags)) {
      if (flag.startsWith(LOCAL_ISSUE_PARENT)) delete flags[flag];
    }
    if (!hasHierarchy(write)) {
      for (const [flag, value] of Object.entries(
        issueMetadata(storedMetadata.vk_flags)
      )) {
        if (flag.startsWith(LOCAL_ISSUE_PARENT)) flags[flag] = value;
      }
      return {
        ...rest,
        extension_metadata: { ...metadata, vk_flags: flags },
      };
    }

    const previous = issue ? readIssueParent(issue) : null;
    const parent =
      'parent_issue_id' in write ? parent_issue_id : (previous?.parent ?? null);
    const order =
      'parent_issue_sort_order' in write
        ? parent_issue_sort_order
        : parent === previous?.parent
          ? previous?.order
          : null;
    if (
      parent !== null &&
      (typeof parent !== 'string' || !ISSUE_ID_PATTERN.test(parent))
    ) {
      throw new Error('Invalid parent issue ID');
    }
    pendingParents.set(write.id, parent);

    const position =
      parent && typeof order === 'number' && Number.isFinite(order)
        ? `/${order}`
        : '';
    if (parent || previous?.parent || previous?.flagged) {
      flags[`${LOCAL_ISSUE_PARENT}${parent ?? 'none'}${position}`] = true;
    }
    return {
      ...rest,
      extension_metadata: { ...metadata, vk_flags: flags },
    };
  });

  for (const [id, parent] of pendingParents) {
    const visited = new Set([id]);
    let ancestor = parent;
    while (ancestor) {
      const issue = current.get(ancestor);
      if (visited.has(ancestor))
        throw new Error('Issue hierarchy cannot contain cycles');
      if (!issue || issue.project_id !== projectId) {
        throw new Error('Parent issue must belong to the same project');
      }
      visited.add(ancestor);
      ancestor = pendingParents.has(ancestor)
        ? (pendingParents.get(ancestor) ?? null)
        : readIssueParent(issue).parent;
    }
  }
  return updates;
}

export async function bulkUpdateProjects(
  updates: BulkUpdateProjectItem[]
): Promise<void> {
  const response = await makeRequest('/v1/projects/bulk', {
    method: 'POST',
    body: JSON.stringify({
      updates: updates.map((u) => ({ id: u.id, ...u.changes })),
    }),
  });
  if (!response.ok) {
    const error = await response.json();
    throw new Error(error.message || 'Failed to bulk update projects');
  }
}

export async function bulkUpdateIssues(
  updates: BulkUpdateIssueItem[],
  projectId?: string
): Promise<void> {
  const writes = await prepareLocalIssueWrites(
    projectId,
    updates.map((u) => ({ id: u.id, ...u.changes }))
  );
  const response = await makeRequest('/v1/issues/bulk', {
    method: 'POST',
    body: JSON.stringify({ updates: writes }),
  });
  if (!response.ok) {
    const error = await response.json();
    throw new Error(error.message || 'Failed to bulk update issues');
  }
}

export interface BulkUpdateProjectStatusItem {
  id: string;
  changes: Partial<UpdateProjectStatusRequest>;
}

export async function bulkUpdateProjectStatuses(
  updates: BulkUpdateProjectStatusItem[]
): Promise<void> {
  const response = await makeRequest('/v1/project_statuses/bulk', {
    method: 'POST',
    body: JSON.stringify({
      updates: updates.map((u) => ({ id: u.id, ...u.changes })),
    }),
  });
  if (!response.ok) {
    const error = await response.json();
    throw new Error(error.message || 'Failed to bulk update project statuses');
  }
}

// ---------------------------------------------------------------------------
// Relay host API functions (served by remote backend)
// ---------------------------------------------------------------------------

export async function listRelayHosts(): Promise<RelayHost[]> {
  const response = await makeRequest('/v1/hosts', { method: 'GET' });
  if (!response.ok) {
    throw await parseErrorResponse(response, 'Failed to list relay hosts');
  }

  const body = (await response.json()) as ListRelayHostsResponse;
  return body.hosts;
}

// ---------------------------------------------------------------------------
// SAS URL cache with TTL — SAS URLs expire after 5 minutes, cache for 4
// ---------------------------------------------------------------------------

const SAS_URL_TTL_MS = 4 * 60 * 1000;

interface CachedSasUrl {
  url: string;
  expiresAt: number;
}

const sasUrlCache = new Map<string, CachedSasUrl>();

// ---------------------------------------------------------------------------
// Utility: SHA-256 file hash
// ---------------------------------------------------------------------------

export async function computeFileHash(file: File): Promise<string> {
  const buffer = await file.arrayBuffer();
  const hash = await crypto.subtle.digest('SHA-256', buffer);
  return Array.from(new Uint8Array(hash))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

// ---------------------------------------------------------------------------
// Utility: Upload to Azure Blob Storage with progress
// ---------------------------------------------------------------------------

export function uploadToAzure(
  uploadUrl: string,
  file: File,
  onProgress?: (pct: number) => void
): Promise<void> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('PUT', uploadUrl, true);
    xhr.setRequestHeader('x-ms-blob-type', 'BlockBlob');
    xhr.setRequestHeader('Content-Type', file.type);

    if (onProgress) {
      xhr.upload.addEventListener('progress', (e) => {
        if (e.lengthComputable) {
          onProgress(Math.round((e.loaded / e.total) * 100));
        }
      });
    }

    xhr.onload = () => {
      if (xhr.status === 201) {
        resolve();
      } else {
        reject(
          new Error(
            `Azure upload failed with status ${xhr.status}: ${xhr.statusText}`
          )
        );
      }
    };

    xhr.onerror = () => {
      reject(new Error('Azure upload failed: network error'));
    };

    xhr.send(file);
  });
}

// ---------------------------------------------------------------------------
// Utility: safe error response parsing (handles non-JSON error bodies)
// ---------------------------------------------------------------------------

async function parseErrorResponse(
  response: Response,
  fallbackMessage: string
): Promise<Error> {
  try {
    const body = await response.json();
    const message = body.error || body.message || fallbackMessage;
    return new Error(`${message} (${response.status} ${response.statusText})`);
  } catch {
    return new Error(
      `${fallbackMessage} (${response.status} ${response.statusText})`
    );
  }
}

// ---------------------------------------------------------------------------
// Attachment API functions
// ---------------------------------------------------------------------------

export async function initAttachmentUpload(
  params: InitUploadRequest
): Promise<InitUploadResponse> {
  const response = await makeRequest('/v1/attachments/init', {
    method: 'POST',
    body: JSON.stringify(params),
  });
  if (!response.ok) {
    throw await parseErrorResponse(
      response,
      'Failed to init attachment upload'
    );
  }
  return response.json();
}

export async function confirmAttachmentUpload(
  params: ConfirmUploadRequest
): Promise<AttachmentWithBlob> {
  const response = await makeRequest('/v1/attachments/confirm', {
    method: 'POST',
    body: JSON.stringify(params),
  });
  if (!response.ok) {
    throw await parseErrorResponse(
      response,
      'Failed to confirm attachment upload'
    );
  }
  return response.json();
}

export async function commitIssueAttachments(
  issueId: string,
  request: CommitAttachmentsRequest
): Promise<CommitAttachmentsResponse> {
  if (!hasRemoteApiUrl()) {
    return { attachments: [] };
  }

  const response = await makeRequest(
    `/v1/issues/${issueId}/attachments/commit`,
    {
      method: 'POST',
      body: JSON.stringify(request),
    }
  );
  if (!response.ok) {
    throw await parseErrorResponse(
      response,
      'Failed to commit issue attachments'
    );
  }
  return response.json();
}

export async function commitCommentAttachments(
  commentId: string,
  request: CommitAttachmentsRequest
): Promise<CommitAttachmentsResponse> {
  if (!hasRemoteApiUrl()) {
    return { attachments: [] };
  }

  const response = await makeRequest(
    `/v1/comments/${commentId}/attachments/commit`,
    {
      method: 'POST',
      body: JSON.stringify(request),
    }
  );
  if (!response.ok) {
    throw await parseErrorResponse(
      response,
      'Failed to commit comment attachments'
    );
  }
  return response.json();
}

export async function deleteAttachment(attachmentId: string): Promise<void> {
  if (!hasRemoteApiUrl()) {
    const response = await fetch(`/api/attachments/${attachmentId}`, {
      method: 'DELETE',
      credentials: 'include',
    });
    if (!response.ok) {
      throw await parseErrorResponse(response, 'Failed to delete attachment');
    }
    return;
  }

  const response = await makeRequest(`/v1/attachments/${attachmentId}`, {
    method: 'DELETE',
  });
  if (!response.ok) {
    throw await parseErrorResponse(response, 'Failed to delete attachment');
  }
}

export async function fetchAttachmentSasUrl(
  attachmentId: string,
  type: 'file' | 'thumbnail'
): Promise<string> {
  if (!hasRemoteApiUrl()) {
    return `/api/attachments/${attachmentId}/file`;
  }

  const cacheKey = `${attachmentId}:${type}`;
  const cached = sasUrlCache.get(cacheKey);
  if (cached && Date.now() < cached.expiresAt) {
    return cached.url;
  }

  const response = await makeRequest(`/v1/attachments/${attachmentId}/${type}`);
  if (!response.ok) {
    throw new Error(
      `Failed to fetch attachment ${type}: ${response.statusText}`
    );
  }

  const data: AttachmentUrlResponse = await response.json();
  sasUrlCache.set(cacheKey, {
    url: data.url,
    expiresAt: Date.now() + SAS_URL_TTL_MS,
  });
  return data.url;
}
