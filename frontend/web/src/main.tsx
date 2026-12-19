import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { App } from "./App.tsx";
import "./styles.css";
import "./styles.palette.css";

// runtime-config.json (and the asset/projection base it configures) is loaded once inside the
// RuntimeProvider boot via loadRuntimeConfig() — no pre-render fetch here.
createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <BrowserRouter>
      <App />
    </BrowserRouter>
  </StrictMode>,
);
