import { createContext } from "react";
import type { WebFactoryReader } from "@akashic/web-ui-v1";

export const ChatFactories = createContext<WebFactoryReader | null>(null);
