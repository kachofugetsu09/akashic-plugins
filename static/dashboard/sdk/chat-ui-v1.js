import { createElement } from "react";

// 同一文档会缓存 SDK 模块，调用时才读取当前聊天版本。
const call = (name) => (...args) => window.__akashicRuntime.ChatUi[name](...args);
const component = (name) => (props) => createElement(window.__akashicRuntime.ChatUi[name], props);
export const render = call("render");
export const copyText = call("copyText");
export const formatDuration = call("formatDuration");
export const Notice = component("Notice");
export const HeaderMarker = component("HeaderMarker");
export const HeaderMarkerActions = component("HeaderMarkerActions");
export const MarqueeText = component("MarqueeText");
export const ChoiceMenu = component("ChoiceMenu");
export const ToolText = component("ToolText");
export const ToolData = component("ToolData");
export const SeparatorDisclosure = component("SeparatorDisclosure");
