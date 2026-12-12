import { createRoot } from "react-dom/client";
import type { ModelPickerBodyProps } from "@akashic/models-ui-v1";
import type { WebFactoryReader } from "@akashic/web-ui-v1";

export function mountModelPicker(factories: WebFactoryReader, host: HTMLElement, props: ModelPickerBodyProps): () => void {
  const ModelPickerBody = factories.get("model.picker.v1");
  const root = createRoot(host);
  root.render(<ModelPickerBody {...props} />);
  return () => root.unmount();
}
