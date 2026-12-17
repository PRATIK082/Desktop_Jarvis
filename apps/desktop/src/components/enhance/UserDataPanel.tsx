import {
  useEffect,
  useId,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import {
  AppWindow,
  Bookmark,
  CheckCircle2,
  Inbox,
  Keyboard,
  Loader2,
  Pencil,
  Plus,
  RefreshCw,
  SlidersHorizontal,
  StickyNote,
  Trash2,
  TriangleAlert,
} from "lucide-react";
import { Button } from "../common/Button";
import { useActStore } from "../../stores/act";

type SectionId =
  "bookmarks" | "shortcuts" | "apps" | "app_notes" | "preferences";

type Notice = { tone: "ok" | "error"; text: string };

interface SectionDef {
  id: SectionId;
  label: string;
  icon: ReactNode;
  emptyTitle: string;
  emptyHint: string;
}

const MAX_ALIASES = 20;
const MAX_NOTE_LINES = 5;

function splitAliases(raw: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const part of raw.split(/[,;]/)) {
    const alias = part.trim();
    if (!alias) continue;
    const key = alias.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(alias);
  }
  return out;
}

function Field({
  id,
  label,
  hint,
  children,
}: {
  id: string;
  label: string;
  hint?: string;
  children: ReactNode;
}) {
  return (
    <div className="space-y-1.5">
      <label
        htmlFor={id}
        className="flex items-baseline justify-between gap-2 text-xs font-medium text-light/90"
      >
        <span>{label}</span>
        {hint ? (
          <span className="font-normal text-status-idle">{hint}</span>
        ) : null}
      </label>
      {children}
    </div>
  );
}

function AliasChips({ aliases }: { aliases: string[] | undefined }) {
  if (!aliases || aliases.length === 0) return null;
  return (
    <div className="flex flex-wrap gap-1.5">
      {aliases.map((alias) => (
        <span
          key={alias}
          className="rounded-full border border-surface-panel/80 bg-surface-graphite px-2 py-0.5 text-[11px] text-status-idle"
        >
          {alias}
        </span>
      ))}
    </div>
  );
}

function EmptyState({
  icon,
  title,
  hint,
}: {
  icon: ReactNode;
  title: string;
  hint: string;
}) {
  return (
    <div className="flex flex-col items-center justify-center rounded-xl border border-dashed border-surface-panel/80 bg-surface-deep/40 px-4 py-8 text-center">
      <div className="mb-3 flex h-10 w-10 items-center justify-center rounded-full border border-accent-cyan/30 bg-accent-cyan/10 text-accent-cyan">
        {icon}
      </div>
      <p className="text-sm font-medium text-light">{title}</p>
      <p className="mt-1 max-w-sm text-xs leading-relaxed text-status-idle">
        {hint}
      </p>
    </div>
  );
}

export function UserDataPanel({ className = "" }: { className?: string }) {
  const userData = useActStore((s) => s.userData);
  const baseUrl = useActStore((s) => s.baseUrl);
  const storeError = useActStore((s) => s.error);
  const refreshUserData = useActStore((s) => s.refreshUserData);
  const applyUserData = useActStore((s) => s.applyUserData);

  const uid = useId();
  const [section, setSection] = useState<SectionId>("bookmarks");
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);

  const [bookmarkForm, setBookmarkForm] = useState({
    name: "",
    url: "",
    aliases: "",
  });
  const [shortcutForm, setShortcutForm] = useState({
    phrase: "",
    keys: "",
    description: "",
  });
  const [appForm, setAppForm] = useState({
    name: "",
    target: "",
    aliases: "",
  });
  const [notesForm, setNotesForm] = useState({ app: "", notes: "" });
  const [prefForm, setPrefForm] = useState({ key: "", value: "" });

  const tabRefs = useRef<Record<SectionId, HTMLButtonElement | null>>({
    bookmarks: null,
    shortcuts: null,
    apps: null,
    app_notes: null,
    preferences: null,
  });

  const bookmarks = userData?.bookmarks ?? [];
  const shortcuts = userData?.shortcuts ?? [];
  const apps = userData?.apps ?? [];
  const appNotes = userData?.app_notes ?? {};
  const preferences = userData?.preferences ?? {};
  const noteEntries = Object.entries(appNotes);
  const prefEntries = Object.entries(preferences);

  const sections: SectionDef[] = [
    {
      id: "bookmarks",
      label: "Bookmarks",
      icon: <Bookmark className="h-4 w-4" aria-hidden="true" />,
      emptyTitle: "No bookmarks saved yet",
      emptyHint:
        "Add the sites you open often. JARVIS matches bookmarks by name or alias when you ask for them.",
    },
    {
      id: "shortcuts",
      label: "Shortcuts",
      icon: <Keyboard className="h-4 w-4" aria-hidden="true" />,
      emptyTitle: "No shortcuts saved yet",
      emptyHint:
        "Teach JARVIS your own phrases, like “morning setup”, and which key combination or action they map to.",
    },
    {
      id: "apps",
      label: "Apps",
      icon: <AppWindow className="h-4 w-4" aria-hidden="true" />,
      emptyTitle: "No apps saved yet",
      emptyHint:
        "Add apps with the name you say and a launch target (executable name, path, or command).",
    },
    {
      id: "app_notes",
      label: "App notes",
      icon: <StickyNote className="h-4 w-4" aria-hidden="true" />,
      emptyTitle: "No app notes saved yet",
      emptyHint:
        "Keep short notes per app so JARVIS has context — up to 5 notes for each app, 200 characters each.",
    },
    {
      id: "preferences",
      label: "Preferences",
      icon: <SlidersHorizontal className="h-4 w-4" aria-hidden="true" />,
      emptyTitle: "No preferences saved yet",
      emptyHint:
        "Store simple key/value settings you want JARVIS to remember, such as your default folder or tone.",
    },
  ];

  const activeSection = sections.find((s) => s.id === section) ?? sections[0];

  const sectionCounts: Record<SectionId, number> = {
    bookmarks: bookmarks.length,
    shortcuts: shortcuts.length,
    apps: apps.length,
    app_notes: noteEntries.length,
    preferences: prefEntries.length,
  };

  useEffect(() => {
    // Only fetch once the sidecar connection is configured; re-run when the
    // base URL appears so opening Settings before connecting still loads data.
    if (!userData && baseUrl) {
      void refreshUserData();
    }
  }, [baseUrl, userData, refreshUserData]);

  const handleRefresh = async () => {
    setRefreshing(true);
    setNotice(null);
    try {
      await refreshUserData();
      const after = useActStore.getState();
      if (after.error) {
        setNotice({ tone: "error", text: after.error });
      } else {
        setNotice({ tone: "ok", text: "User data refreshed." });
      }
    } catch (err) {
      setNotice({
        tone: "error",
        text: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setRefreshing(false);
    }
  };

  const selectSection = (next: SectionId) => {
    setSection(next);
    setNotice(null);
  };

  const onTabKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const order = sections.map((s) => s.id);
    const index = order.indexOf(section);
    let nextIndex: number | null = null;
    if (event.key === "ArrowRight" || event.key === "ArrowDown") {
      nextIndex = (index + 1) % order.length;
    } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
      nextIndex = (index - 1 + order.length) % order.length;
    } else if (event.key === "Home") {
      nextIndex = 0;
    } else if (event.key === "End") {
      nextIndex = order.length - 1;
    }
    if (nextIndex === null) return;
    event.preventDefault();
    const next = order[nextIndex];
    selectSection(next);
    tabRefs.current[next]?.focus();
  };

  const runAction = async (
    key: string,
    action: string,
    payload: Record<string, unknown>,
    successMessage: string,
  ): Promise<boolean> => {
    setBusyKey(key);
    setNotice(null);
    try {
      await applyUserData(action, payload);
      const after = useActStore.getState();
      if (after.error) {
        setNotice({ tone: "error", text: after.error });
        return false;
      }
      setNotice({ tone: "ok", text: successMessage });
      return true;
    } catch (err) {
      setNotice({
        tone: "error",
        text: err instanceof Error ? err.message : String(err),
      });
      return false;
    } finally {
      setBusyKey(null);
    }
  };

  const submitBookmark = async (event: FormEvent) => {
    event.preventDefault();
    const name = bookmarkForm.name.trim();
    const url = bookmarkForm.url.trim();
    if (!name) {
      setNotice({ tone: "error", text: "Give the bookmark a name." });
      return;
    }
    if (name.length > 120) {
      setNotice({
        tone: "error",
        text: "Bookmark names can be at most 120 characters.",
      });
      return;
    }
    if (!/^(https?:\/\/|mailto:)/i.test(url)) {
      setNotice({
        tone: "error",
        text: "Enter a URL that starts with http://, https://, or mailto:.",
      });
      return;
    }
    const aliases = splitAliases(bookmarkForm.aliases);
    if (aliases.length > MAX_ALIASES) {
      setNotice({
        tone: "error",
        text: `Use at most ${MAX_ALIASES} aliases.`,
      });
      return;
    }
    if (aliases.some((a) => a.length > 80)) {
      setNotice({
        tone: "error",
        text: "Each alias can be at most 80 characters.",
      });
      return;
    }
    const ok = await runAction(
      "add-bookmark",
      "add_bookmark",
      { name, url, aliases },
      `Saved bookmark “${name}”.`,
    );
    if (ok) setBookmarkForm({ name: "", url: "", aliases: "" });
  };

  const submitShortcut = async (event: FormEvent) => {
    event.preventDefault();
    const phrase = shortcutForm.phrase.trim();
    const keys = shortcutForm.keys.trim();
    const description = shortcutForm.description.trim();
    if (!phrase) {
      setNotice({ tone: "error", text: "Enter the phrase you want to say." });
      return;
    }
    if (phrase.length > 120) {
      setNotice({
        tone: "error",
        text: "Shortcut phrases can be at most 120 characters.",
      });
      return;
    }
    if (!keys) {
      setNotice({
        tone: "error",
        text: "Enter the keys or action for this shortcut.",
      });
      return;
    }
    if (keys.length > 80) {
      setNotice({
        tone: "error",
        text: "Shortcut keys can be at most 80 characters.",
      });
      return;
    }
    const ok = await runAction(
      "add-shortcut",
      "add_shortcut",
      { phrase, keys, description },
      `Saved shortcut “${phrase}”.`,
    );
    if (ok) setShortcutForm({ phrase: "", keys: "", description: "" });
  };

  const submitApp = async (event: FormEvent) => {
    event.preventDefault();
    const name = appForm.name.trim();
    const target = appForm.target.trim();
    if (!name) {
      setNotice({ tone: "error", text: "Give the app a name." });
      return;
    }
    if (name.length > 120) {
      setNotice({
        tone: "error",
        text: "App names can be at most 120 characters.",
      });
      return;
    }
    if (!target) {
      setNotice({
        tone: "error",
        text: "Enter a launch target for the app.",
      });
      return;
    }
    const aliases = splitAliases(appForm.aliases);
    if (aliases.length > MAX_ALIASES) {
      setNotice({
        tone: "error",
        text: `Use at most ${MAX_ALIASES} aliases.`,
      });
      return;
    }
    if (aliases.some((a) => a.length > 80)) {
      setNotice({
        tone: "error",
        text: "Each alias can be at most 80 characters.",
      });
      return;
    }
    const ok = await runAction(
      "add-app",
      "add_app",
      { name, target, aliases },
      `Saved app “${name}”.`,
    );
    if (ok) setAppForm({ name: "", target: "", aliases: "" });
  };

  const submitNotes = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const app = notesForm.app.trim();
    const notes = notesForm.notes
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
    if (!app) {
      setNotice({ tone: "error", text: "Enter the app name." });
      return;
    }
    if (app.length > 256) {
      setNotice({
        tone: "error",
        text: "App names can be at most 256 characters.",
      });
      return;
    }
    if (notes.length === 0) {
      setNotice({ tone: "error", text: "Write at least one note." });
      return;
    }
    if (notes.length > MAX_NOTE_LINES) {
      setNotice({
        tone: "error",
        text: `Keep it to ${MAX_NOTE_LINES} notes per app — remove a line or two.`,
      });
      return;
    }
    if (notes.some((line) => line.length > 200)) {
      setNotice({
        tone: "error",
        text: "Each note can be at most 200 characters.",
      });
      return;
    }
    const ok = await runAction(
      "save-notes",
      "set_app_notes",
      { app, notes },
      `Saved notes for “${app}”.`,
    );
    if (ok) setNotesForm({ app: "", notes: "" });
  };

  const submitPreference = async (event: FormEvent) => {
    event.preventDefault();
    const key = prefForm.key.trim();
    const value = prefForm.value.trim();
    if (!key) {
      setNotice({ tone: "error", text: "Enter a preference key." });
      return;
    }
    if (key.length > 80) {
      setNotice({
        tone: "error",
        text: "Preference keys can be at most 80 characters.",
      });
      return;
    }
    if (value.length > 500) {
      setNotice({
        tone: "error",
        text: "Preference values can be at most 500 characters.",
      });
      return;
    }
    const ok = await runAction(
      "set-preference",
      "set_preference",
      { key, value },
      `Saved preference “${key}”.`,
    );
    if (ok) setPrefForm({ key: "", value: "" });
  };

  const displayNotice: Notice | null =
    notice ?? (storeError ? { tone: "error", text: storeError } : null);

  const isLoadingSnapshot = !userData && refreshing;
  const inputClass =
    "block w-full rounded-lg border border-surface-panel bg-surface-deep px-3 py-2 text-sm text-light placeholder:text-status-idle/60 focus:border-accent-cyan/60 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent-cyan";

  return (
    <section
      className={`panel hud-panel overflow-hidden ${className}`}
      aria-labelledby={`${uid}-title`}
    >
      <header className="flex flex-wrap items-start justify-between gap-3 border-b border-surface-panel px-4 py-3.5">
        <div className="flex min-w-0 items-start gap-3">
          <div className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-accent-cyan/30 bg-accent-cyan/10 text-accent-cyan">
            <Inbox className="h-4 w-4" aria-hidden="true" />
          </div>
          <div className="min-w-0">
            <h2
              id={`${uid}-title`}
              className="text-sm font-semibold tracking-wide text-light"
            >
              User data
            </h2>
            <p className="mt-0.5 text-xs leading-relaxed text-status-idle">
              Bookmarks, shortcuts, apps, notes and preferences JARVIS knows.
              Everything stays on this computer.
            </p>
          </div>
        </div>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          onClick={() => void handleRefresh()}
          disabled={refreshing || busyKey !== null}
        >
          <RefreshCw
            className={`mr-1.5 h-3.5 w-3.5 ${refreshing ? "animate-spin" : ""}`}
            aria-hidden="true"
          />
          {refreshing ? "Refreshing…" : "Refresh"}
        </Button>
      </header>

      <div
        role="tablist"
        aria-label="User data sections"
        onKeyDown={onTabKeyDown}
        className="scrollbar-thin flex gap-1 overflow-x-auto border-b border-surface-panel bg-surface-deep/40 px-2 py-2"
      >
        {sections.map((item) => {
          const active = item.id === section;
          return (
            <button
              key={item.id}
              ref={(el) => {
                tabRefs.current[item.id] = el;
              }}
              type="button"
              role="tab"
              id={`${uid}-tab-${item.id}`}
              aria-selected={active}
              aria-controls={`${uid}-panel-${item.id}`}
              tabIndex={active ? 0 : -1}
              onClick={() => selectSection(item.id)}
              className={`inline-flex shrink-0 items-center gap-2 rounded-lg px-3 py-2 text-xs font-medium transition-colors ${
                active
                  ? "bg-accent-cyan/15 text-accent-cyan ring-1 ring-inset ring-accent-cyan/40"
                  : "text-status-idle hover:bg-surface-panel/60 hover:text-light"
              }`}
            >
              {item.icon}
              <span>{item.label}</span>
              <span
                className={`rounded-full px-1.5 py-0.5 text-[10px] font-semibold tabular-nums ${
                  active
                    ? "bg-accent-cyan/20 text-accent-cyan"
                    : "bg-surface-panel/70 text-status-idle"
                }`}
              >
                {sectionCounts[item.id]}
              </span>
            </button>
          );
        })}
      </div>

      {displayNotice ? (
        <div className="px-4 pt-3">
          <div
            role={displayNotice.tone === "error" ? "alert" : "status"}
            aria-live="polite"
            className={`flex items-start gap-2 rounded-lg border px-3 py-2 text-xs ${
              displayNotice.tone === "error"
                ? "border-status-error/30 bg-status-error/10 text-status-error"
                : "border-status-ok/30 bg-status-ok/10 text-status-ok"
            }`}
          >
            {displayNotice.tone === "error" ? (
              <TriangleAlert
                className="mt-0.5 h-3.5 w-3.5 shrink-0"
                aria-hidden="true"
              />
            ) : (
              <CheckCircle2
                className="mt-0.5 h-3.5 w-3.5 shrink-0"
                aria-hidden="true"
              />
            )}
            <span className="leading-relaxed">{displayNotice.text}</span>
          </div>
        </div>
      ) : null}

      <div className="p-4">
        {isLoadingSnapshot ? (
          <div className="flex flex-col items-center justify-center rounded-xl border border-surface-panel/70 bg-surface-deep/40 px-4 py-10 text-center">
            <Loader2
              className="mb-3 h-6 w-6 animate-spin text-accent-cyan"
              aria-hidden="true"
            />
            <p className="text-sm text-light">Loading your saved data…</p>
            <p className="mt-1 text-xs text-status-idle">
              Asking the sidecar for your local user data file.
            </p>
          </div>
        ) : (
          <div
            role="tabpanel"
            id={`${uid}-panel-${section}`}
            aria-labelledby={`${uid}-tab-${section}`}
            tabIndex={0}
            className="space-y-4 focus:outline-none"
          >
            {section === "bookmarks" ? (
              <>
                <form
                  onSubmit={(e) => void submitBookmark(e)}
                  className="rounded-xl border border-surface-panel/80 bg-surface-deep/40 p-3.5"
                  aria-label="Add bookmark"
                >
                  <div className="grid gap-3 sm:grid-cols-2">
                    <Field id={`${uid}-bm-name`} label="Name">
                      <input
                        id={`${uid}-bm-name`}
                        type="text"
                        value={bookmarkForm.name}
                        onChange={(e) =>
                          setBookmarkForm((f) => ({
                            ...f,
                            name: e.target.value,
                          }))
                        }
                        maxLength={120}
                        placeholder="e.g. Project board"
                        autoComplete="off"
                        className={inputClass}
                      />
                    </Field>
                    <Field id={`${uid}-bm-url`} label="URL">
                      <input
                        id={`${uid}-bm-url`}
                        type="text"
                        inputMode="url"
                        value={bookmarkForm.url}
                        onChange={(e) =>
                          setBookmarkForm((f) => ({
                            ...f,
                            url: e.target.value,
                          }))
                        }
                        placeholder="https://example.com/board"
                        autoComplete="off"
                        spellCheck={false}
                        className={inputClass}
                      />
                    </Field>
                    <div className="sm:col-span-2">
                      <Field
                        id={`${uid}-bm-aliases`}
                        label="Aliases"
                        hint="Optional · comma-separated"
                      >
                        <input
                          id={`${uid}-bm-aliases`}
                          type="text"
                          value={bookmarkForm.aliases}
                          onChange={(e) =>
                            setBookmarkForm((f) => ({
                              ...f,
                              aliases: e.target.value,
                            }))
                          }
                          placeholder="board, sprint board"
                          autoComplete="off"
                          className={inputClass}
                        />
                      </Field>
                    </div>
                  </div>
                  <div className="mt-3 flex justify-end">
                    <Button
                      type="submit"
                      variant="primary"
                      size="sm"
                      isLoading={busyKey === "add-bookmark"}
                      disabled={busyKey !== null}
                    >
                      <Plus className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
                      {busyKey === "add-bookmark" ? "Saving…" : "Add bookmark"}
                    </Button>
                  </div>
                </form>

                {bookmarks.length === 0 ? (
                  <EmptyState
                    icon={activeSection.icon}
                    title={activeSection.emptyTitle}
                    hint={activeSection.emptyHint}
                  />
                ) : (
                  <ul className="space-y-2">
                    {bookmarks.map((item) => (
                      <li
                        key={item.name}
                        className="flex items-start justify-between gap-3 rounded-lg border border-surface-panel/70 bg-surface-graphite/60 px-3 py-2.5"
                      >
                        <div className="min-w-0 space-y-1">
                          <div className="flex items-center gap-2">
                            <Bookmark
                              className="h-3.5 w-3.5 shrink-0 text-accent-cyan"
                              aria-hidden="true"
                            />
                            <span className="truncate text-sm font-medium text-light">
                              {item.name}
                            </span>
                          </div>
                          <p
                            className="truncate text-xs text-status-idle"
                            title={item.url}
                          >
                            {item.url}
                          </p>
                          <AliasChips aliases={item.aliases} />
                        </div>
                        <Button
                          type="button"
                          variant="danger"
                          size="sm"
                          className="px-2"
                          aria-label={`Delete bookmark ${item.name}`}
                          title="Delete bookmark"
                          disabled={busyKey !== null}
                          onClick={() =>
                            void runAction(
                              `remove-bookmark:${item.name}`,
                              "remove_bookmark",
                              { name: item.name },
                              `Removed bookmark “${item.name}”.`,
                            )
                          }
                        >
                          {busyKey === `remove-bookmark:${item.name}` ? (
                            <Loader2
                              className="h-3.5 w-3.5 animate-spin"
                              aria-hidden="true"
                            />
                          ) : (
                            <Trash2
                              className="h-3.5 w-3.5"
                              aria-hidden="true"
                            />
                          )}
                        </Button>
                      </li>
                    ))}
                  </ul>
                )}
              </>
            ) : null}

            {section === "shortcuts" ? (
              <>
                <form
                  onSubmit={(e) => void submitShortcut(e)}
                  className="rounded-xl border border-surface-panel/80 bg-surface-deep/40 p-3.5"
                  aria-label="Add shortcut"
                >
                  <div className="grid gap-3 sm:grid-cols-2">
                    <Field id={`${uid}-sc-phrase`} label="Phrase">
                      <input
                        id={`${uid}-sc-phrase`}
                        type="text"
                        value={shortcutForm.phrase}
                        onChange={(e) =>
                          setShortcutForm((f) => ({
                            ...f,
                            phrase: e.target.value,
                          }))
                        }
                        maxLength={120}
                        placeholder="e.g. focus mode"
                        autoComplete="off"
                        className={inputClass}
                      />
                    </Field>
                    <Field id={`${uid}-sc-keys`} label="Keys or action">
                      <input
                        id={`${uid}-sc-keys`}
                        type="text"
                        value={shortcutForm.keys}
                        onChange={(e) =>
                          setShortcutForm((f) => ({
                            ...f,
                            keys: e.target.value,
                          }))
                        }
                        maxLength={80}
                        placeholder="e.g. ctrl+shift+f"
                        autoComplete="off"
                        spellCheck={false}
                        className={inputClass}
                      />
                    </Field>
                    <div className="sm:col-span-2">
                      <Field
                        id={`${uid}-sc-desc`}
                        label="Description"
                        hint="Optional"
                      >
                        <input
                          id={`${uid}-sc-desc`}
                          type="text"
                          value={shortcutForm.description}
                          onChange={(e) =>
                            setShortcutForm((f) => ({
                              ...f,
                              description: e.target.value,
                            }))
                          }
                          placeholder="What this shortcut helps you do"
                          autoComplete="off"
                          className={inputClass}
                        />
                      </Field>
                    </div>
                  </div>
                  <div className="mt-3 flex justify-end">
                    <Button
                      type="submit"
                      variant="primary"
                      size="sm"
                      isLoading={busyKey === "add-shortcut"}
                      disabled={busyKey !== null}
                    >
                      <Plus className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
                      {busyKey === "add-shortcut" ? "Saving…" : "Add shortcut"}
                    </Button>
                  </div>
                </form>

                {shortcuts.length === 0 ? (
                  <EmptyState
                    icon={activeSection.icon}
                    title={activeSection.emptyTitle}
                    hint={activeSection.emptyHint}
                  />
                ) : (
                  <ul className="space-y-2">
                    {shortcuts.map((item) => (
                      <li
                        key={item.phrase}
                        className="flex items-start justify-between gap-3 rounded-lg border border-surface-panel/70 bg-surface-graphite/60 px-3 py-2.5"
                      >
                        <div className="min-w-0 space-y-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <Keyboard
                              className="h-3.5 w-3.5 shrink-0 text-accent-cyan"
                              aria-hidden="true"
                            />
                            <span className="text-sm font-medium text-light">
                              “{item.phrase}”
                            </span>
                            <span className="inline-flex flex-wrap items-center gap-1">
                              {item.keys.split("+").map((part, idx) => (
                                <kbd
                                  key={`${part}-${idx}`}
                                  className="rounded border border-surface-panel bg-surface-deep px-1.5 py-0.5 font-mono text-[10px] text-light/90"
                                >
                                  {part.trim() || "+"}
                                </kbd>
                              ))}
                            </span>
                          </div>
                          {item.description ? (
                            <p className="text-xs leading-relaxed text-status-idle">
                              {item.description}
                            </p>
                          ) : null}
                        </div>
                        <Button
                          type="button"
                          variant="danger"
                          size="sm"
                          className="px-2"
                          aria-label={`Delete shortcut ${item.phrase}`}
                          title="Delete shortcut"
                          disabled={busyKey !== null}
                          onClick={() =>
                            void runAction(
                              `remove-shortcut:${item.phrase}`,
                              "remove_shortcut",
                              { phrase: item.phrase },
                              `Removed shortcut “${item.phrase}”.`,
                            )
                          }
                        >
                          {busyKey === `remove-shortcut:${item.phrase}` ? (
                            <Loader2
                              className="h-3.5 w-3.5 animate-spin"
                              aria-hidden="true"
                            />
                          ) : (
                            <Trash2
                              className="h-3.5 w-3.5"
                              aria-hidden="true"
                            />
                          )}
                        </Button>
                      </li>
                    ))}
                  </ul>
                )}
              </>
            ) : null}

            {section === "apps" ? (
              <>
                <form
                  onSubmit={(e) => void submitApp(e)}
                  className="rounded-xl border border-surface-panel/80 bg-surface-deep/40 p-3.5"
                  aria-label="Add app"
                >
                  <div className="grid gap-3 sm:grid-cols-2">
                    <Field id={`${uid}-app-name`} label="Name">
                      <input
                        id={`${uid}-app-name`}
                        type="text"
                        value={appForm.name}
                        onChange={(e) =>
                          setAppForm((f) => ({ ...f, name: e.target.value }))
                        }
                        maxLength={120}
                        placeholder="e.g. Notes"
                        autoComplete="off"
                        className={inputClass}
                      />
                    </Field>
                    <Field id={`${uid}-app-target`} label="Launch target">
                      <input
                        id={`${uid}-app-target`}
                        type="text"
                        value={appForm.target}
                        onChange={(e) =>
                          setAppForm((f) => ({ ...f, target: e.target.value }))
                        }
                        placeholder="Executable name, path, or command"
                        autoComplete="off"
                        spellCheck={false}
                        className={inputClass}
                      />
                    </Field>
                    <div className="sm:col-span-2">
                      <Field
                        id={`${uid}-app-aliases`}
                        label="Aliases"
                        hint="Optional · comma-separated"
                      >
                        <input
                          id={`${uid}-app-aliases`}
                          type="text"
                          value={appForm.aliases}
                          onChange={(e) =>
                            setAppForm((f) => ({
                              ...f,
                              aliases: e.target.value,
                            }))
                          }
                          placeholder="notepad, scratchpad"
                          autoComplete="off"
                          className={inputClass}
                        />
                      </Field>
                    </div>
                  </div>
                  <div className="mt-3 flex justify-end">
                    <Button
                      type="submit"
                      variant="primary"
                      size="sm"
                      isLoading={busyKey === "add-app"}
                      disabled={busyKey !== null}
                    >
                      <Plus className="mr-1.5 h-3.5 w-3.5" aria-hidden="true" />
                      {busyKey === "add-app" ? "Saving…" : "Add app"}
                    </Button>
                  </div>
                </form>

                {apps.length === 0 ? (
                  <EmptyState
                    icon={activeSection.icon}
                    title={activeSection.emptyTitle}
                    hint={activeSection.emptyHint}
                  />
                ) : (
                  <ul className="space-y-2">
                    {apps.map((item) => (
                      <li
                        key={item.name}
                        className="flex items-start justify-between gap-3 rounded-lg border border-surface-panel/70 bg-surface-graphite/60 px-3 py-2.5"
                      >
                        <div className="min-w-0 space-y-1">
                          <div className="flex items-center gap-2">
                            <AppWindow
                              className="h-3.5 w-3.5 shrink-0 text-accent-cyan"
                              aria-hidden="true"
                            />
                            <span className="truncate text-sm font-medium text-light">
                              {item.name}
                            </span>
                          </div>
                          <p
                            className="truncate font-mono text-[11px] text-status-idle"
                            title={item.target}
                          >
                            {item.target}
                          </p>
                          <AliasChips aliases={item.aliases} />
                        </div>
                        <Button
                          type="button"
                          variant="danger"
                          size="sm"
                          className="px-2"
                          aria-label={`Delete app ${item.name}`}
                          title="Delete app"
                          disabled={busyKey !== null}
                          onClick={() =>
                            void runAction(
                              `remove-app:${item.name}`,
                              "remove_app",
                              { name: item.name },
                              `Removed app “${item.name}”.`,
                            )
                          }
                        >
                          {busyKey === `remove-app:${item.name}` ? (
                            <Loader2
                              className="h-3.5 w-3.5 animate-spin"
                              aria-hidden="true"
                            />
                          ) : (
                            <Trash2
                              className="h-3.5 w-3.5"
                              aria-hidden="true"
                            />
                          )}
                        </Button>
                      </li>
                    ))}
                  </ul>
                )}
              </>
            ) : null}

            {section === "app_notes" ? (
              <>
                <form
                  onSubmit={(e) => void submitNotes(e)}
                  className="rounded-xl border border-surface-panel/80 bg-surface-deep/40 p-3.5"
                  aria-label="Save app notes"
                >
                  <div className="space-y-3">
                    <Field id={`${uid}-notes-app`} label="App name">
                      <input
                        id={`${uid}-notes-app`}
                        type="text"
                        value={notesForm.app}
                        onChange={(e) =>
                          setNotesForm((f) => ({ ...f, app: e.target.value }))
                        }
                        maxLength={256}
                        placeholder="e.g. Notes"
                        autoComplete="off"
                        className={inputClass}
                      />
                    </Field>
                    <Field
                      id={`${uid}-notes-body`}
                      label="Notes"
                      hint="One per line · up to 5"
                    >
                      <textarea
                        id={`${uid}-notes-body`}
                        value={notesForm.notes}
                        onChange={(e) =>
                          setNotesForm((f) => ({
                            ...f,
                            notes: e.target.value,
                          }))
                        }
                        rows={3}
                        placeholder={
                          "Use the “Work” folder for meeting notes\nPin the weekly checklist"
                        }
                        className={`${inputClass} resize-y leading-relaxed`}
                      />
                    </Field>
                  </div>
                  <div className="mt-3 flex flex-wrap items-center justify-end gap-2">
                    {notesForm.app || notesForm.notes ? (
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        onClick={() => setNotesForm({ app: "", notes: "" })}
                      >
                        Clear
                      </Button>
                    ) : null}
                    <Button
                      type="submit"
                      variant="primary"
                      size="sm"
                      isLoading={busyKey === "save-notes"}
                      disabled={busyKey !== null}
                    >
                      {busyKey === "save-notes"
                        ? "Saving…"
                        : notesForm.app &&
                            Object.prototype.hasOwnProperty.call(
                              appNotes,
                              notesForm.app.trim(),
                            )
                          ? "Replace notes"
                          : "Save notes"}
                    </Button>
                  </div>
                </form>

                {noteEntries.length === 0 ? (
                  <EmptyState
                    icon={activeSection.icon}
                    title={activeSection.emptyTitle}
                    hint={activeSection.emptyHint}
                  />
                ) : (
                  <ul className="space-y-2">
                    {noteEntries.map(([app, notes]) => (
                      <li
                        key={app}
                        className="rounded-xl border border-surface-panel/70 bg-surface-graphite/60"
                      >
                        <div className="flex items-center justify-between gap-2 border-b border-surface-panel/60 px-3 py-2">
                          <div className="flex min-w-0 items-center gap-2">
                            <StickyNote
                              className="h-3.5 w-3.5 shrink-0 text-accent-cyan"
                              aria-hidden="true"
                            />
                            <span className="truncate text-sm font-medium text-light">
                              {app}
                            </span>
                            <span className="shrink-0 text-[11px] text-status-idle">
                              {notes.length}{" "}
                              {notes.length === 1 ? "note" : "notes"}
                            </span>
                          </div>
                          <div className="flex shrink-0 items-center gap-1">
                            <Button
                              type="button"
                              variant="ghost"
                              size="sm"
                              className="px-2"
                              aria-label={`Edit notes for ${app}`}
                              title="Edit notes"
                              disabled={busyKey !== null}
                              onClick={() => {
                                setNotesForm({
                                  app,
                                  notes: notes.join("\n"),
                                });
                                setNotice(null);
                              }}
                            >
                              <Pencil
                                className="h-3.5 w-3.5"
                                aria-hidden="true"
                              />
                            </Button>
                            <Button
                              type="button"
                              variant="danger"
                              size="sm"
                              className="px-2"
                              aria-label={`Delete notes for ${app}`}
                              title="Delete notes"
                              disabled={busyKey !== null}
                              onClick={() =>
                                void runAction(
                                  `remove-notes:${app}`,
                                  "remove_app_notes",
                                  { app },
                                  `Removed notes for “${app}”.`,
                                )
                              }
                            >
                              {busyKey === `remove-notes:${app}` ? (
                                <Loader2
                                  className="h-3.5 w-3.5 animate-spin"
                                  aria-hidden="true"
                                />
                              ) : (
                                <Trash2
                                  className="h-3.5 w-3.5"
                                  aria-hidden="true"
                                />
                              )}
                            </Button>
                          </div>
                        </div>
                        <ul className="space-y-1 px-3 py-2.5 text-sm text-light/90">
                          {notes.map((line, index) => (
                            <li
                              key={`${index}-${line}`}
                              className="flex gap-2 leading-relaxed"
                            >
                              <span
                                className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-accent-cyan/80"
                                aria-hidden="true"
                              />
                              <span className="min-w-0 break-words">
                                {line}
                              </span>
                            </li>
                          ))}
                        </ul>
                      </li>
                    ))}
                  </ul>
                )}
              </>
            ) : null}

            {section === "preferences" ? (
              <>
                <form
                  onSubmit={(e) => void submitPreference(e)}
                  className="rounded-xl border border-surface-panel/80 bg-surface-deep/40 p-3.5"
                  aria-label="Save preference"
                >
                  <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_minmax(0,1.4fr)]">
                    <Field id={`${uid}-pref-key`} label="Key">
                      <input
                        id={`${uid}-pref-key`}
                        type="text"
                        value={prefForm.key}
                        onChange={(e) =>
                          setPrefForm((f) => ({ ...f, key: e.target.value }))
                        }
                        maxLength={80}
                        placeholder="e.g. default_folder"
                        autoComplete="off"
                        spellCheck={false}
                        className={inputClass}
                      />
                    </Field>
                    <Field id={`${uid}-pref-value`} label="Value">
                      <input
                        id={`${uid}-pref-value`}
                        type="text"
                        value={prefForm.value}
                        onChange={(e) =>
                          setPrefForm((f) => ({ ...f, value: e.target.value }))
                        }
                        maxLength={500}
                        placeholder="e.g. Documents/Projects"
                        autoComplete="off"
                        className={inputClass}
                      />
                    </Field>
                  </div>
                  <div className="mt-3 flex justify-end">
                    <Button
                      type="submit"
                      variant="primary"
                      size="sm"
                      isLoading={busyKey === "set-preference"}
                      disabled={busyKey !== null}
                    >
                      {busyKey === "set-preference"
                        ? "Saving…"
                        : "Save preference"}
                    </Button>
                  </div>
                </form>

                {prefEntries.length === 0 ? (
                  <EmptyState
                    icon={activeSection.icon}
                    title={activeSection.emptyTitle}
                    hint={activeSection.emptyHint}
                  />
                ) : (
                  <ul className="space-y-2">
                    {prefEntries.map(([key, value]) => (
                      <li
                        key={key}
                        className="flex items-start justify-between gap-3 rounded-lg border border-surface-panel/70 bg-surface-graphite/60 px-3 py-2.5"
                      >
                        <div className="min-w-0 space-y-1">
                          <div className="flex items-center gap-2">
                            <SlidersHorizontal
                              className="h-3.5 w-3.5 shrink-0 text-accent-cyan"
                              aria-hidden="true"
                            />
                            <span className="truncate font-mono text-xs font-medium text-light">
                              {key}
                            </span>
                          </div>
                          <p className="break-words text-sm text-light/85">
                            {String(value)}
                          </p>
                        </div>
                        <Button
                          type="button"
                          variant="danger"
                          size="sm"
                          className="px-2"
                          aria-label={`Delete preference ${key}`}
                          title="Delete preference"
                          disabled={busyKey !== null}
                          onClick={() =>
                            void runAction(
                              `remove-preference:${key}`,
                              "remove_preference",
                              { key },
                              `Removed preference “${key}”.`,
                            )
                          }
                        >
                          {busyKey === `remove-preference:${key}` ? (
                            <Loader2
                              className="h-3.5 w-3.5 animate-spin"
                              aria-hidden="true"
                            />
                          ) : (
                            <Trash2
                              className="h-3.5 w-3.5"
                              aria-hidden="true"
                            />
                          )}
                        </Button>
                      </li>
                    ))}
                  </ul>
                )}
              </>
            ) : null}
          </div>
        )}
      </div>
    </section>
  );
}
