import { describe, it, expect } from "vitest";
import {
  planSlotDownloads,
  extensionOf,
  type PlanSlotDownloadsInput,
} from "@/lib/publications/slotDownloads";

const PUBLIC_URL = "https://cdn.example.com";

function input(over: Partial<PlanSlotDownloadsInput> = {}): PlanSlotDownloadsInput {
  return {
    video: { ok: true, source: "caption", r2Key: "outputs/captions/u/1/auto.mp4", localUrl: null, fileName: null, sizeBytes: null },
    captionsExpected: true,
    cover: {
      status: "SELECTED",
      finalCoverUrl: `${PUBLIC_URL}/covers/abc/final.jpg`,
      finalCoverKey: "covers/abc/final.jpg",
      staleSince: null,
    },
    coverMode: "autoPack",
    baseName: "@agence - Villa - 2026-12-11",
    publicUrl: PUBLIC_URL,
    ...over,
  };
}

describe("planSlotDownloads — vidéo", () => {
  it("vidéo sous-titrée = prête, nommée d'après la publication", () => {
    const { video } = planSlotDownloads(input());
    expect(video).toMatchObject({
      state: "ready",
      r2Key: "outputs/captions/u/1/auto.mp4",
      fileName: "@agence - Villa - 2026-12-11.mp4",
      badge: null,
    });
  });

  it("rendu sans sous-titres attendus = prêt", () => {
    const { video } = planSlotDownloads(
      input({
        captionsExpected: false,
        video: { ok: true, source: "render", r2Key: "renders/x.mp4", localUrl: null, fileName: null, sizeBytes: null },
      }),
    );
    expect(video.state).toBe("ready");
  });

  it("sous-titres attendus mais pas incrustés = à vérifier (jamais pré-cochée)", () => {
    const { video } = planSlotDownloads(
      input({
        video: { ok: true, source: "version", r2Key: "publications/s/v.mov", localUrl: null, fileName: "montage final.mov", sizeBytes: 1 },
      }),
    );
    expect(video).toMatchObject({ state: "warn", badge: "Sans sous-titres", fileName: "@agence - Villa - 2026-12-11.mov" });
  });

  it("aucune vidéo = pas prête", () => {
    const { video } = planSlotDownloads(input({ video: { ok: false, reason: "no_video" } }));
    expect(video).toEqual({ state: "unavailable", badge: "Pas prête", hint: expect.any(String) });
  });

  it("publication image : pas de vidéo, sans parler de « pas prête »", () => {
    const { video } = planSlotDownloads(input({ video: { ok: false, reason: "image_post" } }));
    expect(video.state).toBe("unavailable");
    expect(video.badge).not.toBe("Pas prête");
  });
});

describe("planSlotDownloads — cover", () => {
  it("cover choisie = prête", () => {
    const { cover } = planSlotDownloads(input());
    expect(cover).toMatchObject({
      state: "ready",
      r2Key: "covers/abc/final.jpg",
      fileName: "@agence - Villa - 2026-12-11 - cover.jpg",
    });
  });

  it("clé absente : dérivée de l'URL publique", () => {
    const { cover } = planSlotDownloads(
      input({ cover: { status: "SELECTED", finalCoverUrl: `${PUBLIC_URL}/c/d.png`, finalCoverKey: null, staleSince: null } }),
    );
    expect(cover).toMatchObject({ state: "ready", r2Key: "c/d.png", fileName: "@agence - Villa - 2026-12-11 - cover.png" });
  });

  it("URL hors du bucket = indisponible", () => {
    const { cover } = planSlotDownloads(
      input({ cover: { status: "SELECTED", finalCoverUrl: "https://ailleurs.com/c.jpg", finalCoverKey: null, staleSince: null } }),
    );
    expect(cover.state).toBe("unavailable");
  });

  it("cover obsolète = à vérifier", () => {
    const { cover } = planSlotDownloads(
      input({ cover: { status: "SELECTED", finalCoverUrl: null, finalCoverKey: "c/old.jpg", staleSince: new Date() } }),
    );
    expect(cover).toMatchObject({ state: "warn", badge: "Obsolète" });
  });

  it("frames prêtes mais aucune choisie = pas prête", () => {
    const { cover } = planSlotDownloads(
      input({ cover: { status: "READY", finalCoverUrl: null, finalCoverKey: null, staleSince: null } }),
    );
    expect(cover).toMatchObject({ state: "unavailable", badge: "Pas prête", hint: "Frame pas encore choisie" });
  });

  it("pas de pack, cover déposée par le monteur = pas prête", () => {
    const { cover } = planSlotDownloads(input({ cover: null, coverMode: "monteurUpload" }));
    expect(cover).toMatchObject({ state: "unavailable", badge: "Pas prête" });
  });

  it("recette sans cover = aucune", () => {
    const { cover } = planSlotDownloads(input({ cover: null, coverMode: "none" }));
    expect(cover).toMatchObject({ state: "unavailable", badge: "Aucune" });
  });
});

describe("extensionOf", () => {
  it("lit l'extension du dernier segment", () => {
    expect(extensionOf("a/b.c/d.JPG", "x")).toBe("jpg");
    expect(extensionOf("a/b.c/d", "mp4")).toBe("mp4");
    expect(extensionOf("a/.hidden", "jpg")).toBe("jpg");
    expect(extensionOf("a/b.mp4?x", "mp4")).toBe("mp4");
  });
});
