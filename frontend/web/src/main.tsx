import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { App } from "./App.tsx";
import "./styles.css";

import { skinReady } from "./lib/skin.ts";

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
// With the tactical skin on (lib/skin.ts), the first render waits for its stylesheet, so the page
// never paints the classic look first.
void skinReady.then(render);
