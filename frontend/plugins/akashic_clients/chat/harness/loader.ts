// 独立开发页没有宿主的内容寻址路由。
export const loadSlot = (url: string) => import(/* @vite-ignore */ url);
export const retryChunk = (url: string, attempt: number) => import(/* @vite-ignore */ `${url}?retry=${attempt}`);
