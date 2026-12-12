import type { ThemeFamilyRegistration, WebHostContextV1, WebUiDisposer } from "@akashic/web-ui-v1";
import palettes from "./palettes.json";

const FAMILIES = palettes as readonly ThemeFamilyRegistration[];

export const themeOnly = true;

export function activate(ctx: Pick<WebHostContextV1, "themes">): WebUiDisposer {
  const disposers = FAMILIES.map((family) => ctx.themes.register(family));
  return () => {
    for (const dispose of [...disposers].reverse()) dispose();
  };
}
