/**
 * GET /api/publications/[id]/download-urls
 *
 * Vidéo finale + cover d'une publication, en URL pré-signées (1 h,
 * `Content-Disposition: attachment`), avec l'état de chacune : prête, à
 * vérifier, ou pas prête. Sert le bouton « Télécharger » de l'en-tête de la
 * fiche, qui pré-coche ce qui est prêt. Les octets vont de R2 au navigateur
 * sans passer par le serveur (même principe que rushes/download-urls).
 *
 * Choix des fichiers : `lib/publications/slotDownloads.ts`.
 *
 * Auth : resolveSlotContext (getUserContext + canUserAccessSlot, 404
 * anti-énumération). Lecture seule : aucune activité journalisée.
 */

import { NextRequest, NextResponse } from "next/server";
import { prisma } from "@/lib/prisma";
import { resolveSlotContext } from "@/lib/services/slot/resolveSlotContext";
import {
  slotEffectivePatternSelect,
  resolveSlotEffectivePattern,
} from "@/lib/services/slot/effectivePattern";
import { resolveSlotFinalVideo } from "@/lib/clientExport/finalVideo";
import { resolveCaptionsMode, isCaptionsEnabled } from "@/lib/publications/captionsMode";
import {
  planSlotDownloads,
  type SlotDownloadPlanItem,
  type SlotDownloadItem,
  type SlotDownloadsResponse,
} from "@/lib/publications/slotDownloads";
import { createPresignedDownloadUrl } from "@/lib/r2";
import { isLocalStorage } from "@/lib/storage";
import { attachmentDisposition, sanitizeFileStem } from "@/lib/transcription/batches";
import { parisDayKey } from "@/lib/date/formatFr";

type Params = { params: Promise<{ id: string }> };

const PRESIGNED_TTL_SECONDS = 3600;

/** URLs signées : jamais en cache. */
const NO_STORE = { "Cache-Control": "no-store" };

const coverPackSelect = {
  status: true,
  finalCoverUrl: true,
  finalCoverKey: true,
  staleSince: true,
} as const;

async function toResponseItem(item: SlotDownloadPlanItem, localStorage: boolean): Promise<SlotDownloadItem> {
  if (item.state === "unavailable") return item;
  const url = localStorage
    ? item.localUrl ?? `/uploads/${item.r2Key}`
    : await createPresignedDownloadUrl(
        item.r2Key,
        item.fileName,
        PRESIGNED_TTL_SECONDS,
        attachmentDisposition(item.fileName),
      );
  return { state: item.state, url, fileName: item.fileName, badge: item.badge, hint: item.hint };
}

export async function GET(_req: NextRequest, { params }: Params) {
  const { id: slotId } = await params;
  const r = await resolveSlotContext(slotId);
  if (r.status === 401) return NextResponse.json({ error: "Non autorisé" }, { status: 401 });
  if (r.status === 404) return NextResponse.json({ error: "Publication introuvable" }, { status: 404 });

  const slot = await prisma.publicationSlot.findUnique({
    where: { id: slotId },
    select: {
      title: true,
      scheduledAt: true,
      createdAt: true,
      currentVersionId: true,
      needsCaptionsModeOverride: true,
      coverModeOverride: true,
      account: { select: { handle: true } },
      ...slotEffectivePatternSelect,
      currentVersion: {
        select: { r2Key: true, fileName: true, fileUrl: true, fileSizeBytes: true, deletedAt: true },
      },
      render: {
        select: { status: true, videoUrl: true, pngUrl: true, coverFramePack: { select: coverPackSelect } },
      },
      // Mêmes filtres que l'export client : un sous-titrage périmé (lié à une
      // ancienne version) ou un aperçu de 6 s n'est pas la vidéo à publier.
      captionJobs: {
        where: { status: "COMPLETED", staleSince: null, previewMode: false },
        orderBy: { createdAt: "desc" },
        select: { outputKey: true, outputUrl: true },
      },
    },
  });
  if (!slot) return NextResponse.json({ error: "Publication introuvable" }, { status: 404 });

  // Même cover que la fiche (page.tsx, `effectiveCoverPack`) : pack de la
  // version courante non périmé, sinon celui du rendu.
  const versionCoverPack = slot.currentVersionId
    ? await prisma.coverFramePack.findFirst({
        where: { publicationVersionId: slot.currentVersionId, staleSince: null },
        orderBy: { createdAt: "desc" },
        select: coverPackSelect,
      })
    : null;
  const coverPack = versionCoverPack ?? slot.render?.coverFramePack ?? null;

  const pattern = resolveSlotEffectivePattern(slot);
  const localStorage = isLocalStorage();
  const publicUrl = process.env.R2_PUBLIC_URL ?? null;

  const title = slot.title?.trim() || pattern?.label || "Publication";
  const day = parisDayKey(slot.scheduledAt ?? slot.createdAt);
  const baseName = sanitizeFileStem(
    [slot.account?.handle ? `@${slot.account.handle}` : null, title, day].filter(Boolean).join(" - "),
    "publication",
  );

  const plan = planSlotDownloads({
    video: resolveSlotFinalVideo(
      { captionJobs: slot.captionJobs, currentVersion: slot.currentVersion, render: slot.render },
      { publicUrl, localStorage },
    ),
    captionsExpected: isCaptionsEnabled(
      resolveCaptionsMode({ slot: { needsCaptionsModeOverride: slot.needsCaptionsModeOverride }, pattern }),
    ),
    cover: coverPack,
    coverMode: slot.coverModeOverride ?? pattern?.coverMode ?? "none",
    baseName,
    publicUrl,
  });

  try {
    const body: SlotDownloadsResponse = {
      video: await toResponseItem(plan.video, localStorage),
      cover: await toResponseItem(plan.cover, localStorage),
    };
    return NextResponse.json(body, { headers: NO_STORE });
  } catch (err) {
    console.error(`[publications/download-urls] presign failed for slotId=${slotId}:`, err);
    return NextResponse.json(
      { error: "Erreur de génération des liens de téléchargement" },
      { status: 500 },
    );
  }
}
