import type {} from "@akashic/web-ui-v1";
import type { ComponentType, KeyboardEvent, PointerEvent, ReactNode, RefObject } from "react";

export interface ShellSpaceItem {
  readonly id: string;
  readonly label: string;
  readonly route: string;
  readonly iconSvg: string;
  readonly alert?: boolean;
  readonly live?: boolean;
  readonly summary?: string;
}

export interface ShellSpaceRect {
  readonly left: number;
  readonly top: number;
  readonly width: number;
  readonly height: number;
}

export interface NavigationRowAction {
  label: string;
  icon: ReactNode;
  disabled?: boolean;
  /** 破坏性动作以 error 墨色呈现，仍走各自的就地确认。 */
  danger?: boolean;
  /** event.preventDefault() 保持菜单开启——就地两段确认使用。 */
  onSelect: (event: Event) => void;
}

export interface ChatSpaceShellRenderContext {
  rail: { readonly collapsed: boolean };
  compact: boolean;
  drawerOpen: boolean;
  openDrawer: () => void;
  closeDrawer: () => void;
  /** 宽屏收起时渲染 SidebarExpandButton，紧凑/移动端渲染 44px compact-navigation-trigger。 */
  navigationTrigger: ReactNode;
}

export interface ChatSpaceShellProps {
  className?: string;
  sidebarLabel?: string;
  renderSidebar: (ctx: {
    inDrawer: boolean;
    closeDrawer: () => void;
    /** 抽屉模式下先关抽屉、待模态遮罩退场后再执行二级弹窗动作（对齐 CompactNavigation.afterClose，防双模态叠加）。 */
    afterClose: (action: () => void) => void;
  }) => ReactNode;
  children: (ctx: ChatSpaceShellRenderContext) => ReactNode;
}

export interface SpaceHeaderActionItem {
  id: string;
  label: string;
  hint?: string;
  icon: ReactNode;
  attention?: boolean;
  active?: boolean;
  keys?: string;
  onSelect: () => void;
}

export interface WorkbenchSplitterOptions {
  workspaceRef: RefObject<HTMLElement | null>;
  panelRef: RefObject<HTMLElement | null>;
  splitterRef: RefObject<HTMLElement | null>;
  cssVarName?: string;
  minPanelPx?: number;
  minChatPx?: number;
  defaultRatio?: number;
  disabled?: boolean;
  onCollapse?: () => void;
}

export interface SpaceFactories {
  "space.shell.v1": ComponentType<ChatSpaceShellProps>;
  "workbench.splitter.v1": (options: WorkbenchSplitterOptions) => {
    applyInitialWidth(host: HTMLElement): void;
    onPointerDown(event: PointerEvent<HTMLDivElement>): void;
    onDoubleClick(): void;
    onKeyDown(event: KeyboardEvent<HTMLDivElement>): void;
  };
  "text.marquee.v1": ComponentType<{ children: ReactNode; still?: boolean }>;
  "session.status.v1": ComponentType<{ status?: "running" | "unread" }>;
  "navigation.rowMenu.v1": ComponentType<{
    title: string;
    actions?: NavigationRowAction[];
    className: string;
    children: ReactNode;
    /** 菜单开合通知；行内确认态等在菜单关闭时复位。 */
    onOpenChange?: (open: boolean) => void;
    /** 搜索隐藏：行保留挂载但整行 display:none，避免大目录逐键收窄时的成批卸载。 */
    hidden?: boolean;
  }>;
  "sidebar.brand.v1": ComponentType<{
    heroRef?: RefObject<HTMLDivElement | null>;
    title: string;
    subtitle?: string;
    trailing?: ReactNode;
  } & ({ iconSvg: string; icon?: never } | { icon: ReactNode; iconSvg?: never })>;
  "sidebar.spaces.v1": ComponentType<{
    activeId: string;
    items: readonly ShellSpaceItem[];
    heroRef?: RefObject<HTMLElement | null>;
    onActivate: (id: string, geometry: { heroRect?: ShellSpaceRect; tileRect?: ShellSpaceRect }) => void;
  }>;
  "sidebar.search.v1": ComponentType<{
    open: boolean;
    query: string;
    placeholder?: string;
    newLabel?: string;
    inputRef?: RefObject<HTMLInputElement | null>;
    triggerRef?: RefObject<HTMLButtonElement | null>;
    onOpen: () => void;
    onClose: (restoreFocus?: boolean) => void;
    onChange: (value: string) => void;
    onNew: () => void;
    onSubmitFirst?: () => void;
    onNavigate?: (event: KeyboardEvent<HTMLInputElement>) => void;
  }>;
  "sidebar.scroll.v1": ComponentType<{
    onKeyDown?: (event: KeyboardEvent<HTMLDivElement>) => void;
    searching?: boolean;
    hasStickyGroup?: boolean;
    children: ReactNode;
  }>;
  "sidebar.disclosure.v1": ComponentType<{
    open: boolean;
    instant?: boolean;
    groupKey?: string;
    header: ReactNode;
    children: ReactNode;
    className?: string;
  }>;
  "sidebar.toolbar.v1": ComponentType<{ children: ReactNode }>;
  "sidebar.footer.v1": ComponentType<{ children: ReactNode }>;
  "space.actions.v1": ComponentType<{
    compact: boolean;
    actions: readonly SpaceHeaderActionItem[];
    showNewButton?: boolean;
    newLabel?: string;
    onNew?: () => void;
  }>;
}

export type NavigationRowMenuProps = React.ComponentProps<SpaceFactories["navigation.rowMenu.v1"]>;
export type SidebarBrandCardProps = React.ComponentProps<SpaceFactories["sidebar.brand.v1"]>;
export type SidebarSpaceDockProps = React.ComponentProps<SpaceFactories["sidebar.spaces.v1"]>;
export type SidebarSearchBarProps = React.ComponentProps<SpaceFactories["sidebar.search.v1"]>;
export type SidebarScrollAreaProps = React.ComponentProps<SpaceFactories["sidebar.scroll.v1"]>;
export type SidebarDisclosureProps = React.ComponentProps<SpaceFactories["sidebar.disclosure.v1"]>;
export type SidebarToolbarProps = React.ComponentProps<SpaceFactories["sidebar.toolbar.v1"]>;
export type SidebarFooterProps = React.ComponentProps<SpaceFactories["sidebar.footer.v1"]>;
export type SpaceHeaderActionsProps = React.ComponentProps<SpaceFactories["space.actions.v1"]>;

declare module "@akashic/web-ui-v1" {
  interface WebFactories extends SpaceFactories {}
}
