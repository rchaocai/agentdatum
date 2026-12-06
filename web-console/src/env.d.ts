/// <reference types="vite/client" />

// VITE_API_BASE names the service origin in a deployment where the
// console is served from a different origin (empty in dev, where the
// Vite proxy makes one origin out of two processes).
interface ImportMetaEnv {
  readonly VITE_API_BASE?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
