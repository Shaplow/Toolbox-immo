"use client";

/**
 * SlotDownloadButton — « Télécharger » vidéo finale + cover d'une publication,
 * en un clic, sans descendre dans les sections de la fiche.
 *
 * Les liens sont demandés à l'ouverture du panneau (URL signées 1 h, donc
 * fraîches à chaque ouverture). Ce qui est prêt est pré-coché ; ce qui ne
 * l'est pas est affiché « Pas prête », case désactivée. Une vidéo pas encore
 * sous-titrée ou une cover obsolète restent cochables, mais jamais d'office.
 *
 * États et choix des fichiers : `lib/publications/slotDownloads.ts`.
 */

import { useCallback, useRef, useState } from "react";
import { Download, Film, Image as ImageIcon, Loader2, type LucideIcon } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { Badge } from "@/components/ui/Badge";
import { Checkbox } from "@/components/ui/Checkbox";
import { Popover } from "@/components/ui/Popover";
import { toast } from "@/components/ui/Toast";
import { triggerDownload, triggerDownloads } from "@/lib/triggerDownloads";
import type { SlotDownloadItem, SlotDownloadsResponse } from "@/lib/publications/slotDownloads";

type FileKey = "video" | "cover";

const ROWS: { key: FileKey; label: string; icon: LucideIcon }[] = [
  { key: "video", label: "Vidéo", icon: Film },
  { key: "cover", label: "Cover", icon: ImageIcon },
];

interface Props {
  slotId: string;
}

export function SlotDownloadButton({ slotId }: Props) {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<SlotDownloadsResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<Record<FileKey, boolean>>({ video: false, cover: false });
  // Ignore la réponse d'une ouverture précédente (ouvrir / fermer / rouvrir vite).
  const requestRef = useRef(0);

  const load = useCallback(async () => {
    const requestId = ++requestRef.current;
    setData(null);
    setError(null);
    try {
      const res = await fetch(`/api/publications/${slotId}/download-urls`, { cache: "no-store" });
      const body = (await res.json().catch(() => ({}))) as Partial<SlotDownloadsResponse> & { error?: string };
      if (requestId !== requestRef.current) return;
      if (!res.ok || !body.video || !body.cover) {
        throw new Error(body.error ?? `Erreur ${res.status}`);
      }
      setData({ video: body.video, cover: body.cover });
      setSelected({ video: body.video.state === "ready", cover: body.cover.state === "ready" });
    } catch (err) {
      if (requestId !== requestRef.current) return;
      setError(err instanceof Error ? err.message : "Erreur de chargement");
    }
  }, [slotId]);

  const handleOpenChange = useCallback(
    (next: boolean) => {
      setOpen(next);
      if (next) void load();
    },
    [load],
  );

  const picked = data
    ? ROWS.map((r) => data[r.key]).filter(
        (item, i): item is Extract<SlotDownloadItem, { url: string }> =>
          item.state !== "unavailable" && selected[ROWS[i].key],
      )
    : [];

  function handleDownload() {
    if (picked.length === 0) return;
    // Même origine (stockage local, dev) : un <a download> suffit et garde le
    // nom. Sinon iframes échelonnés (cf. lib/triggerDownloads).
    const sameOrigin = picked.filter((p) => p.url.startsWith("/"));
    const remote = picked.filter((p) => !p.url.startsWith("/"));
    sameOrigin.forEach((p) => triggerDownload(p.url, p.fileName));
    triggerDownloads(remote.map((p) => p.url));
    toast.success(picked.length > 1 ? "2 téléchargements lancés" : "Téléchargement lancé");
    setOpen(false);
  }

  const ctaLabel =
    picked.length === 2
      ? "Télécharger les deux"
      : picked.length === 1
        ? picked[0] === data?.video
          ? "Télécharger la vidéo"
          : "Télécharger la cover"
        : "Télécharger";

  return (
    <Popover
      open={open}
      onOpenChange={handleOpenChange}
      align="end"
      label="Télécharger vidéo et cover"
      trigger={
        <Button variant="outline" size="sm" icon={Download}>
          Télécharger
        </Button>
      }
    >
      {!data && !error && (
        <p className="flex items-center gap-2 py-2 text-[13px] text-muted-foreground">
          <Loader2 size={14} className="animate-spin" aria-hidden />
          Préparation des liens…
        </p>
      )}

      {error && <p className="py-1 text-[13px] text-danger-700">{error}</p>}

      {data && (
        <div className="space-y-3">
          <div className="space-y-1">
            {ROWS.map(({ key, label, icon: Icon }) => {
              const item = data[key];
              const disabled = item.state === "unavailable";
              const toggle = () => {
                if (!disabled) setSelected((s) => ({ ...s, [key]: !s[key] }));
              };
              return (
                <div
                  key={key}
                  onClick={toggle}
                  className={`flex items-start gap-2.5 rounded-md px-2 py-1.5 ${
                    disabled ? "opacity-70" : "cursor-pointer hover:bg-accent"
                  }`}
                >
                  <Checkbox
                    size="sm"
                    className="mt-0.5"
                    checked={!disabled && selected[key]}
                    disabled={disabled}
                    label={label}
                    onChange={toggle}
                  />
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5">
                      <Icon size={13} className="shrink-0 text-muted-foreground" aria-hidden />
                      <span className="text-[13px] font-medium text-foreground">{label}</span>
                      {item.badge && (
                        <Badge size="sm" variant={item.state === "warn" ? "warning" : "default"} className="ml-auto">
                          {item.badge}
                        </Badge>
                      )}
                    </div>
                    <p className="mt-0.5 text-[11px] text-muted-foreground">{item.hint}</p>
                  </div>
                </div>
              );
            })}
          </div>

          <Button
            size="sm"
            icon={Download}
            className="w-full"
            disabled={picked.length === 0}
            onClick={handleDownload}
          >
            {ctaLabel}
          </Button>
        </div>
      )}
    </Popover>
  );
}
