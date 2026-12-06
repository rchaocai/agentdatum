import { describe, expect, it } from "vitest";

import { charsPerTick } from "./useTypewriter";

describe("charsPerTick", () => {
  it("never types slower than two characters per tick", () => {
    expect(charsPerTick(0)).toBe(2);
    expect(charsPerTick(10)).toBe(2);
  });

  it("scales so long answers finish in about three seconds", () => {
    expect(charsPerTick(180)).toBe(2); // clamped up from 1
    expect(charsPerTick(1800)).toBe(10);
    expect(charsPerTick(18000)).toBe(100);
  });
});
