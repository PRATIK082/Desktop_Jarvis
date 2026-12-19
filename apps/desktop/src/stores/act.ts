import { create } from "zustand";
import type {
  ActMode,
  ActOutcome,
  ActRunExtra,
  ActRunResult,
  ActState,
  ActTask,
  Annotation,
  ClockEntry,
  DoctorCheck,
  DoctorReport,
  PendingConfirmation,
  UserDataSnapshot,
} from "../../../../packages/contracts/src/index.ts";
import {
  confirmAct,
  fetchActState,
  fetchClocks,
  fetchDoctor,
  fetchUserData,
  runActScript,
  setActMode,
  userDataAction,
  type ActApiConfig,
} from "../api/act";

const VALID_MODES: readonly ActMode[] = [
  "dry_run",
  "background",
  "drive",
  "guide",
];

function isActMode(value: unknown): value is ActMode {
  return typeof value === "string" && VALID_MODES.includes(value as ActMode);
}

function errorMessage(err: unknown): string {
  if (err instanceof Error && err.message) return err.message;
  if (typeof err === "string" && err) return err;
  return "Request failed.";
}

function stringArray(value: unknown): string[] | undefined {
  if (!Array.isArray(value)) return undefined;
  return value.filter((item): item is string => typeof item === "string");
}

function normalizePending(value: unknown): PendingConfirmation | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const row = value as Record<string, unknown>;
  if (typeof row.id !== "string" || row.id === "") return null;
  return {
    id: row.id,
    command_line: typeof row.command_line === "number" ? row.command_line : 0,
    command_raw: typeof row.command_raw === "string" ? row.command_raw : "",
    reason: typeof row.reason === "string" ? row.reason : "",
    expires_at: typeof row.expires_at === "number" ? row.expires_at : 0,
    ttl_s: typeof row.ttl_s === "number" ? row.ttl_s : 0,
  };
}

function normalizeTasks(value: unknown): ActTask[] | undefined {
  if (!Array.isArray(value)) return undefined;
  const tasks: ActTask[] = [];
  for (const item of value) {
    if (!item || typeof item !== "object") continue;
    const row = item as Record<string, unknown>;
    if (typeof row.title !== "string") continue;
    const task: ActTask = {
      title: row.title,
      status: typeof row.status === "string" ? row.status : "open",
    };
    if (typeof row.active === "boolean") task.active = row.active;
    tasks.push(task);
  }
  return tasks;
}

function stringList(value: unknown): string[] | undefined {
  if (!Array.isArray(value)) return undefined;
  const out: string[] = [];
  for (const item of value) {
    if (typeof item === "string" && item.length > 0) out.push(item);
  }
  return out;
}

function normalizeAnnotations(value: unknown): Annotation[] {
  if (!Array.isArray(value)) return [];
  return value.filter(
    (item): item is Annotation =>
      Boolean(item) &&
      typeof item === "object" &&
      !Array.isArray(item) &&
      typeof (item as { kind?: unknown }).kind === "string",
  );
}

function normalizeOutcomes(value: unknown): ActOutcome[] {
  if (!Array.isArray(value)) return [];
  const rows: ActOutcome[] = [];
  for (const item of value) {
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    const row = item as Record<string, unknown>;
    const line =
      typeof row.line === "number" && Number.isFinite(row.line) ? row.line : 0;
    const raw = typeof row.raw === "string" ? row.raw : "";
    const verb = typeof row.verb === "string" ? row.verb : "";
    const status = typeof row.status === "string" ? row.status : "";
    if (!raw && !verb && !status) continue;
    const outcome: ActOutcome = { line, raw, verb, status };
    if (typeof row.message === "string") outcome.message = row.message;
    if (
      row.annotation &&
      typeof row.annotation === "object" &&
      !Array.isArray(row.annotation)
    ) {
      outcome.annotation = row.annotation as Annotation;
    }
    if (row.data && typeof row.data === "object" && !Array.isArray(row.data)) {
      outcome.data = row.data as Record<string, unknown>;
    }
    rows.push(outcome);
  }
  return rows;
}

function normalizeUserData(value: unknown): UserDataSnapshot {
  const row =
    value && typeof value === "object" && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : {};
  const bookmarks: UserDataSnapshot["bookmarks"] = [];
  if (Array.isArray(row.bookmarks)) {
    for (const item of row.bookmarks) {
      if (!item || typeof item !== "object" || Array.isArray(item)) continue;
      const entry = item as Record<string, unknown>;
      if (typeof entry.name !== "string" || typeof entry.url !== "string") {
        continue;
      }
      const bookmark: UserDataSnapshot["bookmarks"][number] = {
        name: entry.name,
        url: entry.url,
      };
      const aliases = stringList(entry.aliases);
      if (aliases && aliases.length > 0) bookmark.aliases = aliases;
      bookmarks.push(bookmark);
    }
  }
  const shortcuts: UserDataSnapshot["shortcuts"] = [];
  if (Array.isArray(row.shortcuts)) {
    for (const item of row.shortcuts) {
      if (!item || typeof item !== "object" || Array.isArray(item)) continue;
      const entry = item as Record<string, unknown>;
      if (typeof entry.phrase !== "string" || typeof entry.keys !== "string") {
        continue;
      }
      const shortcut: UserDataSnapshot["shortcuts"][number] = {
        phrase: entry.phrase,
        keys: entry.keys,
      };
      if (typeof entry.description === "string" && entry.description) {
        shortcut.description = entry.description;
      }
      shortcuts.push(shortcut);
    }
  }
  const apps: UserDataSnapshot["apps"] = [];
  if (Array.isArray(row.apps)) {
    for (const item of row.apps) {
      if (!item || typeof item !== "object" || Array.isArray(item)) continue;
      const entry = item as Record<string, unknown>;
      if (typeof entry.name !== "string" || typeof entry.target !== "string") {
        continue;
      }
      const app: UserDataSnapshot["apps"][number] = {
        name: entry.name,
        target: entry.target,
      };
      const aliases = stringList(entry.aliases);
      if (aliases && aliases.length > 0) app.aliases = aliases;
      apps.push(app);
    }
  }
  const noteMap: Record<string, string[]> = {};
  if (
    row.app_notes &&
    typeof row.app_notes === "object" &&
    !Array.isArray(row.app_notes)
  ) {
    for (const [app, notes] of Object.entries(
      row.app_notes as Record<string, unknown>,
    )) {
      if (Array.isArray(notes)) {
        noteMap[app] = notes.filter(
          (note): note is string => typeof note === "string",
        );
      }
    }
  }
  const preferences: Record<string, string> = {};
  if (
    row.preferences &&
    typeof row.preferences === "object" &&
    !Array.isArray(row.preferences)
  ) {
    for (const [key, val] of Object.entries(
      row.preferences as Record<string, unknown>,
    )) {
      preferences[key] =
        typeof val === "string" ? val : val == null ? "" : String(val);
    }
  }
  return {
    bookmarks,
    shortcuts,
    apps,
    app_notes: noteMap,
    preferences,
  };
}

function normalizeDoctorReport(value: unknown): DoctorReport {
  const row =
    value && typeof value === "object" && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : {};
  const checks: DoctorCheck[] = [];
  if (Array.isArray(row.checks)) {
    for (const item of row.checks) {
      if (!item || typeof item !== "object" || Array.isArray(item)) continue;
      const entry = item as Record<string, unknown>;
      if (typeof entry.id !== "string") continue;
      const check: DoctorCheck = {
        id: entry.id,
        label:
          typeof entry.label === "string" && entry.label
            ? entry.label
            : entry.id,
        status: typeof entry.status === "string" ? entry.status : "warn",
      };
      if (typeof entry.detail === "string") check.detail = entry.detail;
      if (typeof entry.fix === "string") check.fix = entry.fix;
      checks.push(check);
    }
  }
  const healthy =
    typeof row.healthy === "boolean"
      ? row.healthy
      : checks.length > 0 && checks.every((check) => check.status !== "fail");
  return {
    healthy,
    checks,
    generated_at: typeof row.generated_at === "string" ? row.generated_at : "",
    platform: typeof row.platform === "string" ? row.platform : "",
  };
}

function normalizeClocks(value: unknown): ClockEntry[] {
  if (!Array.isArray(value)) return [];
  const out: ClockEntry[] = [];
  for (const item of value) {
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    const row = item as Record<string, unknown>;
    const num = (key: keyof ClockEntry): number => {
      const raw = row[key as string];
      return typeof raw === "number" && Number.isFinite(raw) ? raw : 0;
    };
    const entry: ClockEntry = {
      timestamp: typeof row.timestamp === "string" ? row.timestamp : "",
      observation_ms: num("observation_ms"),
      transport_ms: num("transport_ms"),
      inference_ms: num("inference_ms"),
      dispatch_ms: num("dispatch_ms"),
      app_response_ms: num("app_response_ms"),
      feedback_ms: num("feedback_ms"),
      total_ms: num("total_ms"),
    };
    if (typeof row.turn_id === "string") entry.turn_id = row.turn_id;
    else if (row.turn_id === null) entry.turn_id = null;
    if (typeof row.mode === "string") entry.mode = row.mode;
    else if (row.mode === null) entry.mode = null;
    if (
      row.detail &&
      typeof row.detail === "object" &&
      !Array.isArray(row.detail)
    ) {
      entry.detail = row.detail as Record<string, unknown>;
    }
    out.push(entry);
  }
  return out;
}

function parseActResult(value: unknown): ActRunResult | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const row = value as Record<string, unknown>;
  if (
    !isActMode(row.mode) ||
    !Array.isArray(row.outcomes) ||
    !Array.isArray(row.annotations)
  ) {
    return null;
  }
  const notes = stringArray(row.notes);
  const tasks = normalizeTasks(row.tasks);
  const spoken = stringArray(row.spoken);
  const result: ActRunResult = {
    ok: typeof row.ok === "boolean" ? row.ok : true,
    mode: row.mode,
    outcomes: normalizeOutcomes(row.outcomes),
    annotations: normalizeAnnotations(row.annotations),
    pending: normalizePending(row.pending),
  };
  if (spoken !== undefined) result.spoken = spoken;
  if (notes !== undefined) result.notes = notes;
  if (typeof row.done === "string") result.done = row.done;
  if (row.telemetry && typeof row.telemetry === "object") {
    result.telemetry = row.telemetry as Record<string, unknown>;
  }
  if (tasks !== undefined) result.tasks = tasks;
  return result;
}

export interface ActStore {
  baseUrl: string;
  token: string | null;
  mode: ActMode;
  pending: PendingConfirmation | null;
  annotations: Annotation[];
  outcomes: ActOutcome[];
  tasks: ActTask[];
  notes: string[];
  lastResult: ActRunResult | null;
  loading: boolean;
  error: string | null;
  userData: UserDataSnapshot | null;
  doctor: DoctorReport | null;
  clocks: ClockEntry[];

  configure: (config: { baseUrl: string; token?: string | null }) => void;
  refreshState: () => Promise<void>;
  applyActState: (state: Partial<ActState>) => void;
  setMode: (mode: ActMode) => Promise<void>;
  runScript: (script: string, extra?: ActRunExtra) => Promise<void>;
  confirm: (approve: boolean) => Promise<void>;
  refreshUserData: () => Promise<void>;
  applyUserData: (
    action: string,
    payload: Record<string, unknown>,
  ) => Promise<void>;
  refreshDoctor: () => Promise<void>;
  refreshClocks: () => Promise<void>;
  handleToolResult: (result: unknown) => boolean;
  clearAnnotations: () => void;
  expireIfNeeded: (nowMs?: number) => void;
}

export const useActStore = create<ActStore>((set, get) => {
  const apiConfig = (): ActApiConfig | null => {
    const { baseUrl, token } = get();
    const trimmed = baseUrl.trim().replace(/\/+$/, "");
    if (!trimmed) return null;
    return { baseUrl: trimmed, token };
  };

  const applyResult = (result: ActRunResult, clearPending = false): void => {
    set((prev) => ({
      mode: isActMode(result.mode) ? result.mode : prev.mode,
      annotations: result.annotations,
      outcomes: result.outcomes,
      pending: clearPending ? null : (result.pending ?? null),
      lastResult: result,
      notes: result.notes ?? prev.notes,
      tasks: result.tasks ?? prev.tasks,
      error: null,
    }));
  };

  // ActRunResult does not carry the persistent task/note list (only the
  // sibling GET /v1/act/state does). After a script that touched tasks or
  // notes, quietly re-read the state so chips stay in sync without touching
  // the loading/error flags used by the active run.
  const syncPersistentState = (result: ActRunResult): void => {
    const touched = result.outcomes.some(
      (outcome) => outcome.verb === "task" || outcome.verb === "note",
    );
    if (!touched) return;
    const config = apiConfig();
    if (!config) return;
    void fetchActState(config)
      .then((state) => {
        const tasks = normalizeTasks(state.tasks);
        const notes = stringArray(state.notes);
        set((prev) => ({
          tasks: tasks ?? prev.tasks,
          notes: notes ?? prev.notes,
        }));
      })
      .catch(() => {
        // Keep the run result; the next state sync will refresh tasks.
      });
  };

  return {
    baseUrl: "",
    token: null,
    mode: "dry_run",
    pending: null,
    annotations: [],
    outcomes: [],
    tasks: [],
    notes: [],
    lastResult: null,
    loading: false,
    error: null,
    userData: null,
    doctor: null,
    clocks: [],

    configure: ({ baseUrl, token }) => {
      set({
        baseUrl: baseUrl.trim().replace(/\/+$/, ""),
        token: token ?? null,
        error: null,
      });
    },

    refreshState: async () => {
      const config = apiConfig();
      if (!config) {
        set({ error: "Sidecar is not connected." });
        return;
      }
      set({ loading: true, error: null });
      try {
        const state: ActState = await fetchActState(config);
        set({
          mode: isActMode(state.mode) ? state.mode : get().mode,
          pending: normalizePending(state.pending),
          tasks: normalizeTasks(state.tasks) ?? [],
          notes: stringArray(state.notes) ?? [],
          loading: false,
          error: null,
        });
      } catch (err) {
        set({ loading: false, error: errorMessage(err) });
      }
    },

    applyActState: (state) => {
      if (!state || typeof state !== "object" || Array.isArray(state)) return;
      const row = state as Record<string, unknown>;
      set((prev) => {
        const tasks = normalizeTasks(row.tasks);
        const notes = stringArray(row.notes);
        return {
          mode: isActMode(row.mode) ? row.mode : prev.mode,
          // A null/absent pending means the sidecar has nothing awaiting
          // confirmation, so stale confirmations are cleared.
          pending: normalizePending(row.pending),
          tasks: tasks ?? prev.tasks,
          notes: notes ?? prev.notes,
        };
      });
    },

    setMode: async (mode) => {
      const previous = get().mode;
      set({ mode, loading: true, error: null });
      const config = apiConfig();
      if (!config) {
        set({
          mode: previous,
          loading: false,
          error: "Sidecar is not connected.",
        });
        return;
      }
      try {
        const state = await setActMode(config, mode);
        set((prev) => ({
          mode: isActMode(state.mode) ? state.mode : mode,
          pending: normalizePending(state.pending),
          tasks: normalizeTasks(state.tasks) ?? prev.tasks,
          notes: stringArray(state.notes) ?? prev.notes,
          loading: false,
          error: null,
        }));
      } catch (err) {
        set({ mode: previous, loading: false, error: errorMessage(err) });
      }
    },

    runScript: async (script, extra) => {
      const config = apiConfig();
      if (!config) {
        set({ error: "Sidecar is not connected." });
        return;
      }
      set({ loading: true, error: null });
      try {
        const raw = await runActScript(config, script, extra);
        const result = parseActResult(raw);
        if (!result) {
          throw new Error("The sidecar returned an invalid action result.");
        }
        applyResult(result);
        syncPersistentState(result);
        set({ loading: false });
      } catch (err) {
        set({ loading: false, error: errorMessage(err) });
      }
    },

    confirm: async (approve) => {
      const pending = get().pending;
      if (!pending) {
        set({ error: "There is no pending confirmation." });
        return;
      }
      const config = apiConfig();
      if (!config) {
        set({ error: "Sidecar is not connected." });
        return;
      }
      set({ loading: true, error: null });
      try {
        const raw = await confirmAct(config, pending.id, approve);
        const result = parseActResult(raw);
        if (!result) {
          throw new Error("The sidecar returned an invalid action result.");
        }
        applyResult(result, true);
        syncPersistentState(result);
        set({ loading: false, pending: null });
      } catch (err) {
        set({ loading: false, error: errorMessage(err) });
      }
    },

    refreshUserData: async () => {
      const config = apiConfig();
      if (!config) {
        set({ error: "Sidecar is not connected." });
        return;
      }
      set({ error: null });
      try {
        const data = await fetchUserData(config);
        set({
          userData: normalizeUserData(data),
          error: null,
        });
      } catch (err) {
        set({ error: errorMessage(err) });
      }
    },

    applyUserData: async (action, payload) => {
      const config = apiConfig();
      if (!config) {
        set({ error: "Sidecar is not connected." });
        return;
      }
      set({ error: null });
      try {
        const data = await userDataAction(config, action, payload);
        set({
          userData: normalizeUserData(data),
          error: null,
        });
      } catch (err) {
        set({ error: errorMessage(err) });
      }
    },

    refreshDoctor: async () => {
      const config = apiConfig();
      if (!config) {
        set({ error: "Sidecar is not connected." });
        return;
      }
      set({ error: null });
      try {
        const report = await fetchDoctor(config);
        set({ doctor: normalizeDoctorReport(report), error: null });
      } catch (err) {
        set({ error: errorMessage(err) });
      }
    },

    refreshClocks: async () => {
      const config = apiConfig();
      if (!config) {
        set({ error: "Sidecar is not connected." });
        return;
      }
      set({ error: null });
      try {
        const entries = await fetchClocks(config);
        set({ clocks: normalizeClocks(entries), error: null });
      } catch (err) {
        set({ error: errorMessage(err) });
      }
    },

    handleToolResult: (value) => {
      const result = parseActResult(value);
      if (!result) return false;
      set((prev) => ({
        mode: result.mode,
        annotations: result.annotations,
        outcomes: result.outcomes,
        lastResult: result,
        pending: result.pending ?? null,
        notes: result.notes ?? prev.notes,
        tasks: result.tasks ?? prev.tasks,
        error: null,
      }));
      syncPersistentState(result);
      return true;
    },

    clearAnnotations: () => set({ annotations: [] }),

    expireIfNeeded: (nowMs = Date.now()) => {
      const pending = get().pending;
      if (!pending) return;
      if (pending.expires_at * 1000 <= nowMs) {
        set({ pending: null });
      }
    },
  };
});
