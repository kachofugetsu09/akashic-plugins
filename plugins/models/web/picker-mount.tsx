import { createRoot } from "react-dom/client";
import type { ModelPickerBodyProps } from "@akashic/models-ui-v1";
import type { WebFactoryReader } from "@akashic/web-ui-v1";

export function mountModelPicker(factories: WebFactoryReader, host: HTMLElement, props: ModelPickerBodyProps): () => void {
  // COMPAT_V3_BRIDGE
  if (!factories || !factories.has("model.picker.v1")) {
    host.textContent = "选择模型需要更新界面插件，请运行 pkg upgrade ui conversation-ui。";
    return () => host.replaceChildren();
  }
  const ModelPickerBody = factories.get("model.picker.v1");
  const root = createRoot(host);
  root.render(<ModelPickerBody {...props} />);
  return () => root.unmount();
}
