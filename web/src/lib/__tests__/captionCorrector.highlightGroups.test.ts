import { describe, expect, it } from "vitest";
import {
  resolveHighlightGroupPolicy,
  validateCorrectedCaptions,
} from "@/lib/captionCorrector";
import type { CaptionPromptAutoHighlight } from "@/lib/captionPrompt";
import type { Caption } from "@/lib/srt";

const auto = (
  mode: CaptionPromptAutoHighlight["mode"],
  enabled = true,
): CaptionPromptAutoHighlight => ({ enabled, mode, placement: "after", prompt: "" });

const source: Caption[] = [
  { index: 1, start: "00:00:00,000", end: "00:00:01,500", text: "une belle maison" },
  { index: 2, start: "00:00:01,500", end: "00:00:03,000", text: "avec piscine" },
];

const withText = (texts: string[]): Caption[] =>
  source.map((caption, i) => ({ ...caption, text: texts[i] }));

describe("validateCorrectedCaptions — groupes de highlight", () => {
  it("ramène {HL:1} au groupe 0 en mode highlight1 (décalage « highlight 1 »)", () => {
    const policy = resolveHighlightGroupPolicy(source, auto("highlight1"));
    const result = validateCorrectedCaptions(
      source,
      withText(["une belle {HL:1}maison{/HL:1}", "avec {HL:0}piscine{/HL:0}"]),
      policy,
    );
    expect(result.captions.map((c) => c.text)).toEqual(["une belle maison", "avec piscine"]);
    expect(new Map(result.highlighted)).toEqual(
      new Map([
        ["1-2", 0],
        ["2-1", 0],
      ]),
    );
  });

  it("ramène un groupe hors politique au groupe 1 en mode highlight2", () => {
    const policy = resolveHighlightGroupPolicy(source, auto("highlight2"));
    const result = validateCorrectedCaptions(
      source,
      withText(["une belle {HL:2}maison{/HL:2}", "avec piscine"]),
      policy,
    );
    expect(result.highlighted).toEqual([["1-2", 1]]);
  });

  it("garde les deux groupes en mode both et retire un groupe inconnu", () => {
    const policy = resolveHighlightGroupPolicy(source, auto("both"));
    const result = validateCorrectedCaptions(
      source,
      withText(["{HL:0}une{/HL:0} {HL:1}belle{/HL:1} {HL:2}maison{/HL:2}", "avec piscine"]),
      policy,
    );
    expect(result.highlighted).toEqual([
      ["1-0", 0],
      ["1-1", 1],
    ]);
  });

  it("retire les highlights ajoutés quand l'auto-highlight est désactivé", () => {
    const policy = resolveHighlightGroupPolicy(source, auto("highlight1", false));
    const result = validateCorrectedCaptions(
      source,
      withText(["une belle {HL:0}maison{/HL:0}", "avec piscine"]),
      policy,
    );
    expect(result.highlighted).toEqual([]);
  });

  it("conserve un groupe déjà présent dans la source, même hors mode auto", () => {
    const highlightedSource = withText(["une belle {HL:1}maison{/HL:1}", "avec piscine"]);
    const policy = resolveHighlightGroupPolicy(highlightedSource, auto("highlight1"));
    const result = validateCorrectedCaptions(highlightedSource, highlightedSource, policy);
    expect(result.highlighted).toEqual([["1-2", 1]]);
  });

  it("rejette toujours une balise que le parseur ne reconnaît pas", () => {
    const policy = resolveHighlightGroupPolicy(source, auto("highlight1"));
    expect(() =>
      validateCorrectedCaptions(source, withText(["une {HL:a}belle{/HL:a} maison", "avec piscine"]), policy),
    ).toThrow(/mal formées/);
  });
});
