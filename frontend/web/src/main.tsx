import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { App } from "./App.tsx";
import "./styles.css";

import "./lib/skin.ts";

// The tactical skin's stylesheet (lib/skin.ts) exists only in a VITE_SKIN_TACTICAL=1 build; there the
// first render waits for it, so the page never paints the classic look first.
const skinModules = import.meta.env.VITE_SKIN_TACTICAL === "1" ? import.meta.glob("./skin/index.ts") : {};
const loadSkin = skinModules["./skin/index.ts"];

// runtime-config.json (and the asset/projection base it configures) is loaded once inside the
// RuntimeProvider boot via loadRuntimeConfig() — no pre-render fetch here.
function render() {
  createRoot(document.getElementById("root")!).render(
    <StrictMode>
      <BrowserRouter>
        <App />
      </BrowserRouter>
    </StrictMode>,
  );
}
if (loadSkin) void loadSkin().catch(() => {}).then(render);
else render();
