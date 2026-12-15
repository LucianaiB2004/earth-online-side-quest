import { describe, expect, it } from "vitest";
import { validateQuest } from "../src/lib/ai";
import {
  LOCAL_QUESTS,
  localQuestCount,
  pickLocalQuest,
} from "../src/lib/localQuests";
import type { LocalTheme } from "../src/lib/localQuests";

describe("built-in quest library", () => {
  it("ships exactly 30 playable cases", () => {
    expect(localQuestCount).toBe(30);
    expect(LOCAL_QUESTS).toHaveLength(30);
  });

  it("every case passes the same schema check as AI output", () => {
    for (const quest of LOCAL_QUESTS) {
      const { theme: _theme, ...payload } = quest;
      expect(() => validateQuest(payload)).not.toThrow();
      expect(payload.isDemo).toBe(false);
    }
  });

  it("titles are unique so the same case is not repeated back to back", () => {
    const titles = LOCAL_QUESTS.map((q) => q.title);
    expect(new Set(titles).size).toBe(titles.length);
  });

  it("covers all three themed entrances", () => {
    for (const theme of ["explore", "sense", "create"] as LocalTheme[]) {
      expect(LOCAL_QUESTS.filter((q) => q.theme === theme).length).toBeGreaterThan(0);
    }
  });

  it("never returns the case the player just saw", () => {
    const previous = LOCAL_QUESTS[0].title;
    for (let i = 0; i < 50; i++) {
      expect(pickLocalQuest(undefined, previous).title).not.toBe(previous);
    }
  });

  it("keeps the requested theme when one is given", () => {
    for (let i = 0; i < 50; i++) {
      const quest = pickLocalQuest("sense");
      expect(LOCAL_QUESTS.find((q) => q.title === quest.title)?.theme).toBe("sense");
    }
  });

  it("hands out fresh copies so play state cannot leak between draws", () => {
    const first = pickLocalQuest(undefined, "");
    first.steps.push("篡改");
    first.rewards[0].amount = 99;
    const same = pickLocalQuest(undefined, "").title === first.title;
    if (same) {
      const again = LOCAL_QUESTS.find((q) => q.title === first.title)!;
      expect(again.steps).not.toContain("篡改");
      expect(again.rewards[0].amount).toBeLessThan(99);
    }
  });
});
