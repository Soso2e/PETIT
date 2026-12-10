globalThis.PETIT_VERSION = "v0.83.2";
globalThis.PETIT_ASSET_VERSION = "0.83.2";

if (typeof window !== "undefined") {
  window.PETIT_VERSION = globalThis.PETIT_VERSION;
  window.PETIT_ASSET_VERSION = globalThis.PETIT_ASSET_VERSION;
}
