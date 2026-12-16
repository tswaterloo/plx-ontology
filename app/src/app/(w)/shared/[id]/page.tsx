"use client";
// One shared item: its content as your access allows, live with everyone else in it, comments
// with @-mentions, versions, and sharing for its owner. A document's editor (registered in
// components/shared/editors.ts) draws the whole document, its comments and the people here.
import { ArtifactFrame } from "@/components/artifact-frame";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useMemo, useState } from "react";
import { CommentsPanel } from "@/components/shared/comments-panel";
import "@/components/shared/editors";
import { FigurePicker } from "@/components/shared/figure-picker";
import { Avatar, colorOf } from "@/components/shared/person";
import { sharedEditor } from "@/components/shared/registry";
import { SharedShareDialog } from "@/components/shared/share-dialog";
import { VersionsPanel } from "@/components/shared/versions-panel";
import { SkeletonLines } from "@/components/ui/skeleton";
import { Toolbar } from "@/components/ui/toolbar";
import { getMe } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { Lock } from "@/lib/icons";
import { getSharedItem, type SharedItem } from "@/lib/shared/api";
import { openSharedDoc, type SharedConn } from "@/lib/shared/sync";

const ROLE: Record<string, string> = { owner: "Owner", edit: "Editor", comment: "Commenter", view: "Viewer" };

function usePresence(conn: SharedConn | null): { name: string; color: string }[] {
  const [people, setPeople] = useState<{ name: string; color: string }[]>([]);
  useEffect(() => {
    if (!conn) return;
    const read = () =>
      setPeople(
        Array.from(conn.awareness.getStates().entries())
          .filter(([id]) => id !== conn.doc.clientID)
          .map(([, s]) => s.user as { name: string; color: string })
          .filter((u) => u?.name),
      );
    read();
    conn.awareness.on("change", read);
    return () => conn.awareness.off("change", read);
  }, [conn]);
  return people;
}

const LOST = "You no longer have access to this item: it was unshared or deleted.";

function Hidden({ reason }: { reason: string }) {
  return (
    <div className="mx-auto mt-16 max-w-[460px] text-center" data-testid="shared-withheld">
      <span className="mx-auto flex size-11 items-center justify-center rounded-full bg-surface-2 text-muted">
        <Lock className="size-5" aria-hidden />
      </span>
      <p className="mt-4 text-[15px] font-semibold text-fg">This item is hidden for you</p>
      <p className="mt-1 text-[13px] leading-relaxed text-muted">{reason}</p>
      <Link href="/artifacts?view=shared" className="mt-5 inline-flex h-8 items-center rounded-md border border-border-strong px-3.5 text-[13px] font-medium text-fg hover:bg-hover">
        Back to Artifacts
      </Link>
    </div>
  );
}

export default function SharedItemPage() {
  const { id } = useParams<{ id: string }>();
  const [item, setItem] = useState<SharedItem | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [conn, setConn] = useState<SharedConn | null>(null);
  const [, setTick] = useState(0);
  const [sharing, setSharing] = useState(false);
  const [picking, setPicking] = useState(false);
  const [tab, setTab] = useState<"comments" | "versions">("comments");
  const [anchor, setAnchor] = useState<{ quote: string; rel?: unknown } | null>(null);

  useEffect(() => {
    // made from a chat just now: the share dialog opens with it
    if (new URLSearchParams(window.location.search).get("share") === "1") setSharing(true);
  }, []);
  useEffect(() => {
    const ctl = new AbortController();
    getSharedItem(id, ctl.signal).then(setItem, (e) => !ctl.signal.aborted && setError(plainError(e)));
    return () => ctl.abort();
  }, [id]);
  const live = item && !item.withheld && (item.kind === "doc" || item.kind === "sheet");
  useEffect(() => {
    if (!live) return;
    let c: SharedConn | null = null;
    let gone = false;
    getMe().then(
      (me) => {
        if (gone) return;
        const name = me.display_name || "Colleague";
        c = openSharedDoc(id, { user: { name, color: colorOf(name) } });
        c.on("status", () => setTick((t) => t + 1));
        setConn(c);
      },
      (e) => setError(plainError(e)),
    );
    return () => {
      gone = true;
      c?.destroy();
      setConn(null);
    };
  }, [id, live]);
  const presence = usePresence(conn);
  const role = conn?.role ?? item?.role ?? "view";
  const canEdit = role === "edit" || role === "owner";
  const canComment = canEdit || role === "comment";
  const entry = useMemo(() => (item?.kind ? sharedEditor(item.kind) : undefined), [item]);

  if (error)
    return (
      <main className="w-full">
        <Toolbar parent={{ label: "Artifacts", href: "/artifacts?view=shared" }} title="Item" pin={false} />
        <Hidden reason={error} />
      </main>
    );
  if (!item)
    return (
      <main className="w-full">
        <Toolbar parent={{ label: "Artifacts", href: "/artifacts?view=shared" }} title="" pin={false} />
        <div className="mx-auto mt-10 max-w-[760px] px-6">
          <SkeletonLines label="Opening the item" />
        </div>
      </main>
    );
  // the socket refused (access revoked, the item deleted): what this screen still holds goes
  // at once, as a reopened page would show nothing
  const withheld = item.withheld ?? (conn?.status === "withheld" ? conn.reason
    : conn?.status === "refused" ? LOST : null);
  const status = conn && conn.status !== "synced" && conn.status !== "withheld" ? (conn.status === "offline" ? "Reconnecting" : "Connecting") : null;
  const Editor = entry?.editor;
  const dialogs = (
    <>
      {sharing && <SharedShareDialog item={item} onChange={setItem} onClose={() => setSharing(false)} />}
    </>
  );

  const toolbar = (
    <Toolbar
      parent={{ label: "Artifacts", href: "/artifacts?view=shared" }}
      title={<span data-testid="shared-item-title">{item.title}</span>}
      pin={false}
      actions={
        withheld ? null : (
          <div className="flex items-center gap-2.5">
            {status && <span className="text-[12.5px] text-muted">{status}</span>}
            {conn?.notice && <span className="max-w-[360px] truncate text-[12.5px] text-late" title={conn.notice}>{conn.notice}</span>}
            {!entry?.full && (
              <>
                <span className="flex -space-x-1.5" aria-label="Also here" data-testid="shared-presence">
                  {presence.map((p, i) => (
                    <Avatar key={`${p.name}-${i}`} name={p.name} color={p.color} size={26} ring />
                  ))}
                </span>
                {item.thread && (
                  <Link href={`/ask?c=${encodeURIComponent(item.thread.replace(/^ask:/, ""))}`} className="text-[12.5px] text-muted hover:text-fg">
                    Open chat
                  </Link>
                )}
                {canEdit && item.kind === "doc" && (
                  <button type="button" onClick={() => setPicking((v) => !v)} data-testid="shared-insert-figure" className="h-8 rounded-md border border-border-strong px-3.5 text-[13px] font-medium text-fg hover:bg-hover">
                    Insert figure
                  </button>
                )}
                {item.role === "owner" && (
                  <button type="button" onClick={() => setSharing(true)} data-testid="shared-share-open" className="h-8 rounded-md bg-accent px-3.5 text-[13px] font-medium text-accent-fg hover:brightness-[1.06]">
                    Share
                  </button>
                )}
              </>
            )}
          </div>
        )
      }
    />
  );

  if (withheld)
    return (
      <main className="w-full" data-testid="shared-item">
        {toolbar}
        <Hidden reason={withheld} />
      </main>
    );

  if (conn && Editor && entry?.full)
    return (
      <main className="w-full" data-testid="shared-item">
        {toolbar}
        <div className="mx-auto w-full max-w-[1240px] px-6 py-5">
          <Editor conn={conn} item={item} readOnly={!canEdit} onShare={item.role === "owner" ? () => setSharing(true) : undefined} onVersions={() => setTab("versions")} onComment={canComment ? setAnchor : undefined} />
        </div>
        {dialogs}
      </main>
    );

  return (
    <main className="w-full" data-testid="shared-item">
      {toolbar}
      <div className="mx-auto grid w-full max-w-[1240px] gap-8 px-6 py-5 lg:grid-cols-[minmax(0,1fr)_320px]">
        <section className="min-w-0 space-y-4">
          <p className="text-[12.5px] text-muted">
            {item.owner_name} · {ROLE[role]}
          </p>
          {picking && <FigurePicker itemId={item.id} onClose={() => setPicking(false)} />}
          {item.kind === "page" && item.page_url ? (
            // framed through a one-time view (a frame's request carries no sign-in header)
            <ArtifactFrame key={item.page_url} src={item.page_url} title={item.title} testId="shared-page-frame" className="h-[72vh] w-full rounded-xl border border-border bg-white" />
          ) : item.kind === "file" && item.file_url ? (
            <a href={item.file_url} className="inline-flex h-9 items-center rounded-md border border-border-strong px-3.5 text-[13px] font-medium text-fg hover:bg-hover">
              Download {item.file_name}
            </a>
          ) : conn && Editor ? (
            <Editor conn={conn} item={item} readOnly={!canEdit} onShare={item.role === "owner" ? () => setSharing(true) : undefined} onVersions={() => setTab("versions")} onComment={canComment ? setAnchor : undefined} />
          ) : (
            <p className="text-[13px] text-muted">{conn ? "This kind of item opens here once its editor is installed." : "Connecting"}</p>
          )}
        </section>
        <aside className="space-y-3">
          <div className="flex gap-4 border-b border-border text-[13px]">
            {(["comments", "versions"] as const)
              .filter((t) => t === "comments" || live)
              .map((t) => (
                <button key={t} type="button" onClick={() => setTab(t)} className={`-mb-px border-b-2 pb-2 ${tab === t ? "border-fg font-medium text-fg" : "border-transparent text-muted hover:text-fg"}`}>
                  {t === "comments" ? "Comments" : "Versions"}
                </button>
              ))}
          </div>
          {tab === "comments" ? (
            <CommentsPanel itemId={item.id} canComment={canComment} draftAnchor={anchor} onAnchorUsed={() => setAnchor(null)} />
          ) : (
            <VersionsPanel itemId={item.id} kind={item.kind ?? "doc"} conn={conn} canEdit={canEdit} />
          )}
        </aside>
      </div>
      {dialogs}
    </main>
  );
}
