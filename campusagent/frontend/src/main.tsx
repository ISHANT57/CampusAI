import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import App from "./App";
import { revalidateIdentity } from "./api/identity";
import "./index.css";

// Refresh the stored identity before it can expire (P1-8). Not awaited.
revalidateIdentity();

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    {/* Opt into v7 behaviour now: it silences the console warnings and
        makes the eventual upgrade a version bump rather than a
        behavioural change discovered in production. */}
    <BrowserRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <App />
    </BrowserRouter>
  </React.StrictMode>,
);
