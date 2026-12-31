import { createContext, useContext } from "react";
import type { NotificationItem } from "../api/client";

export interface AppToast {
  id?: string;
  type: "success" | "error" | "warning" | "info";
  title?: string;
  message: string;
  retry?: () => void;
  duration?: number;
}

export interface NotificationContextValue {
  notifications: NotificationItem[];
  unreadCount: number;
  markAsRead: (id: number) => Promise<void>;
  markAllAsRead: () => Promise<void>;
  refresh: () => Promise<void>;
  latestToast: NotificationItem | null;
  clearToast: () => void;
  showToast: (toast: AppToast) => void;
  appToast: AppToast | null;
  clearAppToast: () => void;
}

export const NotificationContext = createContext<NotificationContextValue | undefined>(undefined);

export function useNotifications() {
  const ctx = useContext(NotificationContext);
  if (!ctx) throw new Error("useNotifications must be used within NotificationProvider");
  return ctx;
}
