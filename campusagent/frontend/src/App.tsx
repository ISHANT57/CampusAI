import { useEffect } from "react";
import { Outlet, Route, Routes, useLocation } from "react-router-dom";
import { NavRail } from "./components/NavRail";
import { Home } from "./pages/Home";
import { Landing } from "./pages/Landing";
import { RunView } from "./pages/RunView";
import { Settings } from "./pages/Settings";

/** The workspace: sidebar plus the page. The landing page (/) sits outside
 *  it, full width, with its own header. */
function Workspace() {
  const location = useLocation();
  useEffect(() => {
    document.title = "CampusBrain Agent"; // the landing page sets its own
  }, []);
  return (
    <div className="flex h-full flex-col md:flex-row">
      <NavRail />
      <main key={location.pathname} className="min-w-0 flex-1 overflow-y-auto">
        <Outlet />
      </main>
    </div>
  );
}

export default function App() {
  return (
    <Routes>
      <Route path="/" element={<Landing />} />
      <Route element={<Workspace />}>
        <Route path="/app" element={<Home />} />
        <Route path="/runs/:id" element={<RunView />} />
        <Route path="/settings" element={<Settings />} />
      </Route>
    </Routes>
  );
}
