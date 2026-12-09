export interface LoadedFile {
  path: string;
  name: string;
  size: number;
  /** Optional URL to open the file in a new tab (e.g. markdown viewer). */
  viewUrl?: string;
}

const STORAGE_KEY = "documents:pending-load-file";
export const DOCUMENTS_ATTACH_FILE_EVENT = "documents:attach-file";

function normalize(raw: unknown): LoadedFile | null {
  if (!raw || typeof raw !== "object") return null;
  const item = raw as Partial<LoadedFile>;
  const path = String(item.path || "").trim();
  const name = String(item.name || "").trim();
  if (!path || !name) return null;
  const size = Number(item.size);
  const viewUrl = String(item.viewUrl || "").trim();
  return {
    path,
    name,
    size: Number.isFinite(size) && size > 0 ? size : 0,
    ...(viewUrl ? { viewUrl } : {}),
  };
}

/** Notify ChatInput to attach a file chip immediately. */
export function dispatchAttachFile(file: LoadedFile): void {
  const normalized = normalize(file);
  if (!normalized) return;
  window.dispatchEvent(
    new CustomEvent(DOCUMENTS_ATTACH_FILE_EVENT, { detail: normalized }),
  );
}

/** Stage a Documents markdown path so it survives brief navigation. */
export function stagePendingLoadFile(file: LoadedFile): void {
  const normalized = normalize(file);
  if (!normalized) return;
  try {
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify(normalized));
  } catch {
    // Ignore quota / private-mode failures; event attach still works.
  }
}

/**
 * Documents 「복사」: stage for chat + attach chip immediately.
 */
export function copyDocumentForChat(file: LoadedFile): void {
  const normalized = normalize(file);
  if (!normalized) return;
  stagePendingLoadFile(normalized);
  dispatchAttachFile(normalized);
}

/** Consume a staged Documents markdown path (optional follow-up attach). */
export function consumePendingLoadFile(): LoadedFile | null {
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    sessionStorage.removeItem(STORAGE_KEY);
    return normalize(JSON.parse(raw));
  } catch {
    try {
      sessionStorage.removeItem(STORAGE_KEY);
    } catch {
      // ignore
    }
    return null;
  }
}
