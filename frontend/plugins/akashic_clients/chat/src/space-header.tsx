import type { SpaceHeaderActionsProps } from "@akashic/space-ui-v1";
import { useRef, useState } from "react";
import { NewChatIcon } from "./new-chat-icon";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { MoreHorizontal } from "lucide-react";

/**
 * 空间标题行动作区（1:1 对齐 Akashic HeaderActions）：
 * - 宽屏逐个展示图标按钮 + 侧栏收起时显示「新会话」；
 * - 紧凑/移动端保留「新会话」直达入口，其余动作收进「⋯」溢出菜单，把顶栏宽度留给标题；
 * - 「⋯」菜单中需获焦的操作（如查找）在 onCloseAutoFocus 解除模态焦点约束后再执行。
 */
export function SpaceHeaderActions({
  compact,
  actions,
  showNewButton = false,
  newLabel = "新会话",
  onNew,
}: SpaceHeaderActionsProps) {
  const [moreOpen, setMoreOpen] = useState(false);
  const pendingRef = useRef<(() => void) | null>(null);

  const newButton = onNew && (compact || showNewButton) ? (
    <button
      type="button"
      className="conversation-heading__action conversation-heading__new"
      aria-label={newLabel}
      data-tip={newLabel}
      onClick={onNew}
    >
      <NewChatIcon size={19} strokeWidth={1.5} />
    </button>
  ) : null;

  if (!compact) {
    return (
      <>
        {actions.map((action) => (
          <button
            key={action.id}
            type="button"
            className="conversation-heading__action"
            data-header-action={action.id}
            data-attention={action.attention || undefined}
            aria-pressed={action.active !== undefined ? action.active : undefined}
            aria-label={action.hint ?? action.label}
            data-tip={action.hint ?? action.label}
            aria-keyshortcuts={action.keys}
            onClick={action.onSelect}
          >
            {action.icon}
          </button>
        ))}
        {newButton}
      </>
    );
  }

  return (
    <>
      {newButton}
      {actions.length > 0 ? (
        <DropdownMenu open={moreOpen} onOpenChange={setMoreOpen}>
          <DropdownMenuTrigger asChild>
            <button
              type="button"
              className="conversation-heading__action conversation-heading__more"
              aria-label="更多操作"
              data-tip="更多操作"
              data-attention={actions.some((a) => a.attention) || undefined}
            >
              <MoreHorizontal size={20} strokeWidth={1.75} aria-hidden="true" />
            </button>
          </DropdownMenuTrigger>
          <DropdownMenuContent
            align="end"
            className="conversation-heading__menu"
            onCloseAutoFocus={(event) => {
              const run = pendingRef.current;
              pendingRef.current = null;
              if (!run) return;
              event.preventDefault();
              run();
            }}
          >
            {actions.map((action, index) => (
              <div key={action.id}>
                {index > 0 && action.id === "workbench" ? <DropdownMenuSeparator /> : null}
                <DropdownMenuItem
                  data-header-action={action.id}
                  data-attention={action.attention || undefined}
                  onSelect={() => { pendingRef.current = action.onSelect; }}
                >
                  {action.icon}
                  <span>{action.label}</span>
                </DropdownMenuItem>
              </div>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      ) : null}
    </>
  );
}
