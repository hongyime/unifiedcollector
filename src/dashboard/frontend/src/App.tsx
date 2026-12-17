import { createElement, lazy, Suspense, type ComponentType } from "react";
import { createBrowserRouter, RouterProvider } from "react-router";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AppShell } from "./components/layout/AppShell";
import { AuthContext, useAuthProvider } from "./hooks/useAuth";
import { DashboardPage } from "./features/collectors/DashboardPage";
import { CollectorsPage } from "./features/collectors/CollectorsPage";
import { CollectorDetailPage } from "./features/collectors/CollectorDetailPage";

// Slimmed 2026-12-14 (Phase 1 F4): kept ops pages only. Per-platform
// feed/browse pages were retired in favour of Telegram source topics
// (realtime_feed) and the control bot; backend API routes unchanged.
// whatsapp/link is a hard keep: it is the only WhatsApp QR linking UI.
const CoveragePage = lazy(() => import("./features/collectors/CoveragePage").then(({ CoveragePage }) => ({ default: CoveragePage })));
const MediaPage = lazy(() => import("./features/collectors/MediaPage").then(({ MediaPage }) => ({ default: MediaPage })));
const DLQPage = lazy(() => import("./features/collectors/DLQPage").then(({ DLQPage }) => ({ default: DLQPage })));
const HealthPage = lazy(() => import("./features/health/HealthPage").then(({ HealthPage }) => ({ default: HealthPage })));
const TargetsPage = lazy(() => import("./features/targets/TargetsPage").then(({ TargetsPage }) => ({ default: TargetsPage })));
const SchedulesPage = lazy(() => import("./features/schedules/SchedulesPage").then(({ SchedulesPage }) => ({ default: SchedulesPage })));
const RunsPage = lazy(() => import("./features/runs/RunsPage").then(({ RunsPage }) => ({ default: RunsPage })));
const ReconPage = lazy(() => import("./features/recon/ReconPage").then(({ ReconPage }) => ({ default: ReconPage })));
const MediaBrowserPage = lazy(() => import("./features/media/MediaBrowserPage").then(({ MediaBrowserPage }) => ({ default: MediaBrowserPage })));
const WhatsAppLinkPage = lazy(() => import("./features/whatsapp/WhatsAppLinkPage").then(({ WhatsAppLinkPage }) => ({ default: WhatsAppLinkPage })));
const LoginPage = lazy(() => import("./features/auth/LoginPage").then(({ LoginPage }) => ({ default: LoginPage })));
const TelegramPage = lazy(() => import("./features/telegram/TelegramPage").then(({ TelegramPage }) => ({ default: TelegramPage })));

function deferred(Page: ComponentType<any>, props: Record<string, unknown> = {}) {
  return <Suspense fallback={<div className="p-6 text-text-muted">Loading…</div>}><Page {...props} /></Suspense>;
}

const queryClient = new QueryClient({
  defaultOptions: {
    queries: { staleTime: 10_000, retry: 1, refetchOnWindowFocus: false },
  },
});

const router = createBrowserRouter([
  {
    path: "/login",
    element: deferred(LoginPage),
  },
  {
    path: "/",
    element: <AppShell />,
    children: [
      { index: true, element: <DashboardPage /> },
      { path: "collectors", element: <CollectorsPage /> },
      { path: "collectors/:source", element: <CollectorDetailPage /> },
      { path: "coverage", element: deferred(CoveragePage) },
      { path: "recon", element: deferred(ReconPage) },
      { path: "targets", element: deferred(TargetsPage) },
      { path: "schedules", element: deferred(SchedulesPage) },
      { path: "runs", element: deferred(RunsPage) },
      { path: "media", element: deferred(MediaPage) },
      { path: "telegram", element: deferred(TelegramPage) },
      { path: "browse", element: deferred(MediaBrowserPage) },
      { path: "whatsapp/link", element: deferred(WhatsAppLinkPage) },
      { path: "dlq", element: deferred(DLQPage) },
      { path: "health", element: deferred(HealthPage) },
    ],
  },
]);

function AuthProvider({ children }: { children: React.ReactNode }) {
  const auth = useAuthProvider();
  return createElement(AuthContext.Provider, { value: auth }, children);
}

export function App() {
  return (
    <AuthProvider>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </AuthProvider>
  );
}
