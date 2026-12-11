/**
 * Téléchargement direct « vidéo + cover » d'une publication : quel fichier
 * proposer, et dans quel état.
 *
 * Chaque fichier a trois états :
 *   - ready       : prêt à publier → case pré-cochée ;
 *   - warn        : téléchargeable mais pas le bon livrable (vidéo pas encore
 *                   sous-titrée, cover d'une ancienne version) → case décochée ;
 *   - unavailable : rien à télécharger (« Pas prête ») → case désactivée.
 *
 * La vidéo suit `resolveSlotFinalVideo` (sous-titrée → montage validé → rendu),
 * le même ordre que l'export client. La cover est le pack que la fiche affiche
 * (cf. `app/(app)/publications/[id]/page.tsx`, `effectiveCoverPack`).
 *
 * Pur : aucun import serveur. Les URL signées sont posées par la route
 * (`api/publications/[id]/download-urls`), qui ne fait que signer `r2Key`.
 */

import { r2KeyFromPublicUrl, type SlotFinalVideo } from "@/lib/clientExport/finalVideo";

export type SlotDownloadState = "ready" | "warn" | "unavailable";

export type SlotDownloadPlanItem =
  | {
      state: "ready" | "warn";
      r2Key: string;
      /** Stockage local (dev) : URL same-origin du fichier, sinon null. */
      localUrl: string | null;
      fileName: string;
      /** Court, affiché en badge (warn uniquement). */
      badge: string | null;
      hint: string;
    }
  | { state: "unavailable"; badge: string; hint: string };

export interface SlotDownloadPlan {
  video: SlotDownloadPlanItem;
  cover: SlotDownloadPlanItem;
}

/** Ce que reçoit le navigateur : l'URL signée remplace la clé. */
export type SlotDownloadItem =
  | { state: "ready" | "warn"; url: string; fileName: string; badge: string | null; hint: string }
  | { state: "unavailable"; badge: string; hint: string };

export interface SlotDownloadsResponse {
  video: SlotDownloadItem;
  cover: SlotDownloadItem;
}

export interface SlotCoverPackInput {
  status: string;
  finalCoverUrl: string | null;
  finalCoverKey: string | null;
  staleSince: Date | string | null;
}

export interface PlanSlotDownloadsInput {
  video: SlotFinalVideo;
  /** La recette prévoit des sous-titres (mode auto ou manuel). */
  captionsExpected: boolean;
  cover: SlotCoverPackInput | null;
  /** Mode cover effectif (override slot > recette) : autoPack | monteurUpload | none. */
  coverMode: string;
  /** Nom de base des fichiers, déjà assaini (sans extension). */
  baseName: string;
  publicUrl: string | null;
}

const NOT_READY = "Pas prête";

/** Extension d'une clé (« jpg », « mp4 »…), ou le repli si absente ou douteuse. */
export function extensionOf(key: string, fallback: string): string {
  const name = key.slice(key.lastIndexOf("/") + 1);
  const dot = name.lastIndexOf(".");
  if (dot <= 0) return fallback;
  const ext = name.slice(dot + 1).toLowerCase();
  return /^[a-z0-9]{1,5}$/.test(ext) ? ext : fallback;
}

function planVideo(input: PlanSlotDownloadsInput): SlotDownloadPlanItem {
  const { video, captionsExpected, baseName } = input;
  if (!video.ok) {
    switch (video.reason) {
      case "image_post":
        return { state: "unavailable", badge: "Aucune", hint: "Publication image, pas de vidéo" };
      case "not_on_r2":
        return { state: "unavailable", badge: "Indisponible", hint: "Fichier absent du stockage" };
      default:
        return { state: "unavailable", badge: NOT_READY, hint: "Aucune vidéo pour l'instant" };
    }
  }

  const file = {
    r2Key: video.r2Key,
    localUrl: video.localUrl,
    fileName: `${baseName}.${extensionOf(video.fileName ?? video.r2Key, "mp4")}`,
  };
  if (video.source === "caption") {
    return { state: "ready", ...file, badge: null, hint: "Avec sous-titres" };
  }
  const sourceLabel = video.source === "version" ? "Montage validé" : "Rendu";
  // Des sous-titres sont prévus mais pas encore incrustés : la vidéo existe,
  // mais ce n'est pas celle à publier. Proposée, jamais pré-cochée.
  if (captionsExpected) {
    return {
      state: "warn",
      ...file,
      badge: "Sans sous-titres",
      hint: `${sourceLabel}, sous-titres pas encore incrustés`,
    };
  }
  return { state: "ready", ...file, badge: null, hint: sourceLabel };
}

function planCover(input: PlanSlotDownloadsInput): SlotDownloadPlanItem {
  const { cover, coverMode, baseName, publicUrl } = input;

  if (cover?.finalCoverUrl || cover?.finalCoverKey) {
    const key = cover.finalCoverKey || r2KeyFromPublicUrl(cover.finalCoverUrl, publicUrl);
    if (!key) {
      return { state: "unavailable", badge: "Indisponible", hint: "Fichier absent du stockage" };
    }
    const file = {
      r2Key: key,
      localUrl: null,
      fileName: `${baseName} - cover.${extensionOf(key, "jpg")}`,
    };
    if (cover.staleSince) {
      return {
        state: "warn",
        ...file,
        badge: "Obsolète",
        hint: "Choisie sur une ancienne version de la vidéo",
      };
    }
    return { state: "ready", ...file, badge: null, hint: "Cover choisie" };
  }

  if (cover) {
    switch (cover.status) {
      case "READY":
        return { state: "unavailable", badge: NOT_READY, hint: "Frame pas encore choisie" };
      case "FAILED":
        return { state: "unavailable", badge: NOT_READY, hint: "La préparation a échoué" };
      default:
        return { state: "unavailable", badge: NOT_READY, hint: "Frames en préparation" };
    }
  }

  switch (coverMode) {
    case "none":
      return { state: "unavailable", badge: "Aucune", hint: "Pas de cover sur cette recette" };
    case "monteurUpload":
      return { state: "unavailable", badge: NOT_READY, hint: "Pas encore déposée par le monteur" };
    default:
      return { state: "unavailable", badge: NOT_READY, hint: "Pas encore préparée" };
  }
}

export function planSlotDownloads(input: PlanSlotDownloadsInput): SlotDownloadPlan {
  return { video: planVideo(input), cover: planCover(input) };
}
